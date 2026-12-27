using System.Reflection;
using Jellyfin.Plugin.Tentacle.HomeScreen;
using Jellyfin.Plugin.Tentacle.Patching;
using Jellyfin.Plugin.Tentacle.Playlists;
using Jellyfin.Plugin.Tentacle.Services;
using Jellyfin.Data.Events.Users;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Events;
using MediaBrowser.Controller.Plugins;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.Tentacle;

/// <summary>
/// Registers plugin services with the Jellyfin DI container
/// and initializes Harmony patches for index.html injection.
/// </summary>
public class PluginServiceRegistrator : IPluginServiceRegistrator
{
    /// <inheritdoc />
    public void RegisterServices(IServiceCollection serviceCollection, IServerApplicationHost applicationHost)
    {
        // Initialize Harmony (loads 0Harmony.dll, patches PhysicalFileProvider)
        ILoggerFactory? loggerFactory = (ILoggerFactory?)applicationHost.GetType()
            .GetProperty("LoggerFactory", BindingFlags.Instance | BindingFlags.NonPublic)?
            .GetValue(applicationHost);

        var logger = loggerFactory?.CreateLogger(typeof(PluginServiceRegistrator).FullName
                                                 ?? nameof(PluginServiceRegistrator));

        logger?.LogInformation("[Tentacle] RegisterServices called. Initializing Harmony patches...");
        HarmonyInit.Initialize(logger);

        // Register services
        serviceCollection.AddSingleton<HomeScreenManager>();
        serviceCollection.AddSingleton<PlaylistManager>();
        serviceCollection.AddSingleton<IHostedService, LibraryDeleteHandler>();
        // Home rows: which show an episode belongs to, so a TV row doesn't read every episode
        serviceCollection.AddSingleton<IHostedService, PlaylistTitles>();
        // Live TV per person: tags on channels and programmes, new users' blocked tags
        serviceCollection.AddSingleton<IHostedService, LiveTvIsolation>();
        serviceCollection.AddSingleton<IHostedService, TimerCancelForwarder>();
        serviceCollection.AddScoped<IEventConsumer<UserCreatedEventArgs>, LiveTvNewUser>();
        // A deleted user's playlist folders Jellyfin leaves behind (a scan would bring them back for everyone)
        serviceCollection.AddScoped<IEventConsumer<UserDeletedEventArgs>, DeletedUserPlaylists>();

        // Tentacle VOD served as HLS re-encodes its video instead of copying
        // it (a resumed play otherwise skips to the next episode, #17966)
        serviceCollection.AddSingleton<VodNoVideoCopyFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<VodNoVideoCopyFilter>());
        // Jellyfin Web plays Tentacle VOD through Jellyfin, never from
        // Tentacle's own address (https mixed content, away from home)
        serviceCollection.AddSingleton<VodWebNoDirectPlayFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<VodWebNoDirectPlayFilter>());
        // Each person sees only the subtitles in their languages; a play tells
        // Tentacle to get the title's subtitles ready (services/subtitles.py)
        // A film's version in the person's language plays first for them (#957)
        serviceCollection.AddSingleton<VersionOrderFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<VersionOrderFilter>());
        serviceCollection.AddSingleton<SubtitleMenuFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<SubtitleMenuFilter>());
        // A Tentacle VOD subtitle Jellyfin is asked for comes from Tentacle's
        // own copy (read in the background); else Jellyfin's read is kept only
        // when it read the whole file
        // Skip intro / Skip credits: Tentacle's times as Jellyfin media segments
        serviceCollection.AddSingleton<MediaBrowser.Controller.MediaSegments.IMediaSegmentProvider, SegmentProvider>();
        // ... read ahead when someone opens a show's page, so the first episode has them
        serviceCollection.AddSingleton<SegmentReadAheadFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<SegmentReadAheadFilter>());
        // ... and again when Jellyfin prunes them because the file changed (#1014)
        serviceCollection.AddSingleton<IHostedService, SegmentRepublisher>();
        serviceCollection.AddSingleton<SubtitleCallerFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<SubtitleCallerFilter>());
        serviceCollection.AddSingleton<IHostedService, VodSubtitleExtractionPatch>();
        serviceCollection.AddSingleton<IHostedService, VodProbeOncePatch>();
        // A provider film or episode (.strm) keeps its .nfo/TMDB length until
        // its first play's probe measures it (#1031)
        serviceCollection.AddSingleton<IHostedService, ShortcutRuntimePatch>();

        // Jellyfin's Download of a provider's title (.strm) sends the video,
        // pulled through Tentacle as a download that gives way to viewers
        serviceCollection.AddSingleton<StrmDownloadFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<StrmDownloadFilter>());

        // One Live TV stream per device: opening a channel closes the one it
        // had open (one-connection IPTV accounts, Jellyfin Web's retries)
        serviceCollection.AddSingleton<OneLiveStreamPerDeviceFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<OneLiveStreamPerDeviceFilter>());

        // A recording in progress as a byte-range list of its own file (#929):
        // followed as it grows, and Jellyfin Web plays it instead of the 10x remux
        serviceCollection.AddSingleton<GrowingRecordings>();
        serviceCollection.AddSingleton<IHostedService>(sp => sp.GetRequiredService<GrowingRecordings>());
        serviceCollection.AddSingleton<GrowingRecordingWebFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<GrowingRecordingWebFilter>());

        // A browser gets a live channel's AAC Main audio re-encoded from the
        // start (it cannot decode it; Jellyfin Web's retries flash for ~10 s)
        serviceCollection.AddSingleton<LiveAacMainAudioFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<LiveAacMainAudioFilter>());

        // Names on the login screen only at home (Jellyfin's /Users/Public)
        serviceCollection.AddSingleton<PublicUsersFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<PublicUsersFilter>());

        // "More Like This" from TMDB and the library's own metadata, not
        // Jellyfin 10.11's random sample (#292): every details page and the TV app
        serviceCollection.AddSingleton<SimilarItemsFilter>();
        serviceCollection.Configure<MvcOptions>(options => options.Filters.AddService<SimilarItemsFilter>());

        logger?.LogInformation("[Tentacle] Services registered successfully.");
    }
}
