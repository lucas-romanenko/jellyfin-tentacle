using Jellyfin.Plugin.Tentacle.Services;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.LiveTv;
using MediaBrowser.Controller.Net;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;

namespace Jellyfin.Plugin.Tentacle.Api;

/// <summary>
/// A Live TV recording in progress as a byte-range HLS list of its own file (#929, see
/// <see cref="GrowingIndex"/>): no remux, so the whole recorded part can be reached at once
/// and a clock reset in the provider's stream is a discontinuity, not the end. Jellyfin Web
/// is sent here by <see cref="GrowingRecordingWebFilter"/>; other clients may ask too.
/// Only for someone who may see the recording; the list ends (<c>#EXT-X-ENDLIST</c>) once
/// Jellyfin stops recording it.
/// </summary>
[ApiController]
[Route("Tentacle/Recordings")]
[Authorize]
public class GrowingRecordingController : ControllerBase
{
    private const int CopyBuffer = 256 * 1024;

    private readonly ILibraryManager _libraryManager;
    private readonly IUserManager _userManager;
    private readonly IRecordingsManager _recordingsManager;
    private readonly IAuthorizationContext _authContext;
    private readonly GrowingRecordings _lists;

    public GrowingRecordingController(
        ILibraryManager libraryManager,
        IUserManager userManager,
        IRecordingsManager recordingsManager,
        IAuthorizationContext authContext,
        GrowingRecordings lists)
    {
        _libraryManager = libraryManager;
        _userManager = userManager;
        _recordingsManager = recordingsManager;
        _authContext = authContext;
        _lists = lists;
    }

    /// <summary>The list: an EVENT playlist of ~6 s byte ranges of the recording's file.</summary>
    /// <param name="itemId">The recording's item id.</param>
    [HttpGet("{itemId}/growing.m3u8")]
    public async Task<ActionResult> Playlist([FromRoute] Guid itemId)
    {
        var (item, token, refusal) = await Find(itemId).ConfigureAwait(false);
        if (item is null)
        {
            return refusal!;
        }

        var idx = _lists.Get(item.Path);
        if (idx is null)
        {
            return NotFound();
        }

        try
        {
            var active = _lists.IsActive(item.Path);
            GrowingRecordings.Catch(idx, active ? 256L << 20 : long.MaxValue);

            // opened cold (the plugin started mid-recording): wait for the first segments a little
            for (var tries = 0; active && idx.Count == 0 && tries < 20; tries++)
            {
                await Task.Delay(500, HttpContext.RequestAborted).ConfigureAwait(false);
                GrowingRecordings.Catch(idx, 256L << 20);
            }

            var uri = "growing.ts" + (string.IsNullOrEmpty(token) ? string.Empty : "?ApiKey=" + Uri.EscapeDataString(token));
            Response.Headers.CacheControl = "no-cache, no-store";
            return new ContentResult
            {
                Content = idx.Playlist(uri, !active),
                ContentType = "application/vnd.apple.mpegurl",
                StatusCode = StatusCodes.Status200OK,
            };
        }
        catch (ObjectDisposedException)
        {
            return StatusCode(StatusCodes.Status503ServiceUnavailable);
        }
    }

    /// <summary>The recording's bytes, by range (206, <c>Content-Range: bytes a-b/size so far</c>).</summary>
    /// <param name="itemId">The recording's item id.</param>
    [HttpGet("{itemId}/growing.ts")]
    public async Task Segment([FromRoute] Guid itemId)
    {
        var (item, _, refusal) = await Find(itemId).ConfigureAwait(false);
        var idx = item is null ? null : _lists.Get(item.Path);
        if (idx is null)
        {
            Response.StatusCode = refusal is StatusCodeResult s ? s.StatusCode
                : refusal is ObjectResult { StatusCode: { } c } ? c : StatusCodes.Status404NotFound;
            return;
        }

        try
        {
            var size = idx.Length;
            var (from, to) = GrowingIndex.ByteRange(Request.Headers.Range.ToString(), size);
            if (from < 0)
            {
                Response.StatusCode = StatusCodes.Status416RangeNotSatisfiable;
                Response.Headers.ContentRange = "bytes */" + size;
                return;
            }

            var partial = Request.Headers.Range.Count > 0;
            Response.StatusCode = partial ? StatusCodes.Status206PartialContent : StatusCodes.Status200OK;
            Response.ContentType = "video/mp2t";
            Response.ContentLength = to - from + 1;
            Response.Headers.AcceptRanges = "bytes";
            if (partial)
            {
                Response.Headers.ContentRange = $"bytes {from}-{to}/{size}";
            }

            var buf = new byte[CopyBuffer];
            var abort = HttpContext.RequestAborted;
            for (var at = from; at <= to;)
            {
                var n = idx.Read(at, buf.AsSpan(0, (int)Math.Min(buf.Length, to - at + 1)));
                if (n <= 0)
                {
                    break;
                }

                await Response.Body.WriteAsync(buf.AsMemory(0, n), abort).ConfigureAwait(false);
                at += n;
                idx.LastUsed = DateTime.UtcNow;
            }
        }
        catch (Exception ex) when (ex is OperationCanceledException or ObjectDisposedException or IOException)
        {
            // the player went away (a seek), or the list was closed: nothing more to send
        }
    }

    // The recording the caller may read, and the caller's token for the segments' URIs.
    private async Task<(Video? Item, string? Token, ActionResult? Refusal)> Find(Guid itemId)
    {
        var info = await _authContext.GetAuthorizationInfo(HttpContext).ConfigureAwait(false);
        var item = _libraryManager.GetItemById(itemId);
        if (item is not Video video || !RecordingFiles.IsRecording(video, _recordingsManager) || !System.IO.File.Exists(video.Path))
        {
            return (null, null, NotFound());
        }

        if (!info.IsApiKey)
        {
            var user = info.UserId.Equals(default) ? null : _userManager.GetUserById(info.UserId);
            if (user is null || !video.IsVisible(user))
            {
                return (null, null, NotFound());
            }
        }

        return (video, info.Token, null);
    }
}
