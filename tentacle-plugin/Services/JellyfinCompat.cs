using System.Reflection;
using Jellyfin.Database.Implementations.Entities;
using MediaBrowser.Controller.Dto;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Playlists;
using MediaBrowser.Model.Dto;

namespace Jellyfin.Plugin.Tentacle.Services;

/// <summary>
/// Jellyfin methods whose signature changed after 10.11.0, the version the
/// plugin is built against (#1013). A direct call compiled against 10.11.0
/// throws MissingMethodException on a Jellyfin that has only the new form, so
/// these find whichever form the running Jellyfin has, once:
/// <list type="bullet">
/// <item>IUserManager.Users (10.11.0) became GetUsers() (later 10.11.x, 12.x)</item>
/// <item>IDtoService.GetBaseItemDtos gained bool skipVisibilityCheck (12.x)</item>
/// <item>IPlaylistManager.AddItemToPlaylistAsync gained int? position before userId (12.x)</item>
/// </list>
/// </summary>
public static class JellyfinCompat
{
    private const BindingFlags Public = BindingFlags.Public | BindingFlags.Instance;

    private static readonly Lazy<MethodInfo> UsersGetter = new(() =>
        typeof(IUserManager).GetMethod("GetUsers", Public, Type.EmptyTypes)
        ?? typeof(IUserManager).GetProperty("Users", Public)?.GetGetMethod()
        ?? throw new MissingMethodException("IUserManager", "GetUsers / Users"));

    private static readonly Lazy<MethodInfo> DtosMethod = new(() =>
        typeof(IDtoService).GetMethods(Public)
            .Where(m => m.Name == nameof(IDtoService.GetBaseItemDtos))
            .Where(m => m.GetParameters() is var p && p.Length >= 3
                        && p[0].ParameterType == typeof(IReadOnlyList<BaseItem>)
                        && p[1].ParameterType == typeof(DtoOptions)
                        && p[2].ParameterType == typeof(User)
                        && p.Skip(3).All(x => x.IsOptional || x.ParameterType == typeof(BaseItem) || x.ParameterType == typeof(bool)))
            .OrderBy(m => m.GetParameters().Length)
            .FirstOrDefault()
        ?? throw new MissingMethodException("IDtoService", "GetBaseItemDtos"));

    private static readonly Lazy<MethodInfo> AddToPlaylistMethod = new(() =>
        typeof(IPlaylistManager).GetMethods(Public)
            .Where(m => m.Name == nameof(IPlaylistManager.AddItemToPlaylistAsync))
            .Where(m => m.GetParameters() is var p && p.Length >= 3
                        && p[0].ParameterType == typeof(Guid)
                        && p[1].ParameterType == typeof(IReadOnlyCollection<Guid>)
                        && p[^1].ParameterType == typeof(Guid)
                        // only an int? position (null = at the end): a plain int would need a
                        // value, and 0 puts the items at the top
                        && p.Skip(2).SkipLast(1).All(x => x.ParameterType == typeof(int?)))
            .OrderBy(m => m.GetParameters().Length)
            .FirstOrDefault()
        ?? throw new MissingMethodException("IPlaylistManager", "AddItemToPlaylistAsync"));

    /// <summary>Every Jellyfin user.</summary>
    public static IEnumerable<User> GetUsers(IUserManager userManager)
        => (IEnumerable<User>)Invoke(UsersGetter.Value, userManager, Array.Empty<object?>())!;

    /// <summary>GetBaseItemDtos(items, options, user): no owner, the visibility check kept.</summary>
    public static IReadOnlyList<BaseItemDto> GetBaseItemDtos(IDtoService dto, IReadOnlyList<BaseItem> items, DtoOptions options, User? user)
    {
        var m = DtosMethod.Value;
        var args = new object?[m.GetParameters().Length];
        args[0] = items;
        args[1] = options;
        args[2] = user;
        FillDefaults(m, args, 3);
        return (IReadOnlyList<BaseItemDto>)Invoke(m, dto, args)!;
    }

    /// <summary>AddItemToPlaylistAsync(playlist, items, user): appended at the end.</summary>
    public static Task AddItemToPlaylistAsync(IPlaylistManager playlists, Guid playlistId, IReadOnlyCollection<Guid> itemIds, Guid userId)
    {
        var m = AddToPlaylistMethod.Value;
        var args = new object?[m.GetParameters().Length];
        args[0] = playlistId;
        args[1] = itemIds;
        args[^1] = userId;
        FillDefaults(m, args, 2, args.Length - 1);
        return (Task)Invoke(m, playlists, args)!;
    }

    private static void FillDefaults(MethodInfo m, object?[] args, int from, int? to = null)
    {
        var p = m.GetParameters();
        for (var i = from; i < (to ?? args.Length); i++)
        {
            args[i] = p[i].HasDefaultValue ? p[i].DefaultValue
                : p[i].ParameterType.IsValueType && Nullable.GetUnderlyingType(p[i].ParameterType) == null
                    ? Activator.CreateInstance(p[i].ParameterType)
                    : null;
        }
    }

    // The callee's own exception, not TargetInvocationException around it
    private static object? Invoke(MethodInfo m, object target, object?[] args)
    {
        try
        {
            return m.Invoke(target, args);
        }
        catch (TargetInvocationException ex) when (ex.InnerException != null)
        {
            System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(ex.InnerException).Throw();
            throw;
        }
    }
}
