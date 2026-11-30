using Jellyfin.Data;
using Jellyfin.Data.Enums;
using Jellyfin.Database.Implementations.Entities;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.Library;
using MediaBrowser.Model.Querying;

namespace Jellyfin.Plugin.MetadataEditor;

internal sealed record Principal(User User, Grant Grant, string? AuthenticatedTailnetLogin = null);
internal sealed record ItemKey(Guid Id, string Name, string Type);

internal sealed class EditorAccess(ILibraryManager library, IUserManager users, IUserViewManager views,
    IServerApplicationHost host, EditorState state)
{
    internal static readonly BaseItemKind[] MediaKinds = [BaseItemKind.Movie, BaseItemKind.Series, BaseItemKind.Season, BaseItemKind.Episode];
    public bool Supported => OperatingSystem.IsLinux() && host.ApplicationVersion == new Version(12, 2, 0, 0)
        && System.Runtime.InteropServices.RuntimeInformation.ProcessArchitecture
            is System.Runtime.InteropServices.Architecture.Arm64 or System.Runtime.InteropServices.Architecture.X64;
    public string ServerVersion => host.ApplicationVersionString;

    public static Plugin PluginInstance => Plugin.Instance ?? throw EditorError.Unavailable();
    public static Settings Settings => PluginInstance.CurrentSettings;

    public void Available()
    {
        if (!Supported || !Settings.Enabled)
            throw EditorError.Unavailable();
    }

    public static bool Enabled(User? user) => user is not null && !user.HasPermission(PermissionKind.IsDisabled)
        && user.IsParentalScheduleAllowed();

    public Principal? Resolve(Guid id)
    {
        if (!Supported || !Settings.Enabled || id == Guid.Empty)
            return null;
        var user = users.GetUserById(id);
        var grant = state.Grant(id);
        return user is not null && Enabled(user) && grant is not null && (Settings.RequireTailnetIdentity == (grant.TailnetLogins.Length != 0))
            ? new Principal(user, grant) : null;
    }

    public User? FindUser(string name) => users.GetUserByName(name);
    public User? UserById(Guid id) => id == Guid.Empty ? null : users.GetUserById(id);
    public IEnumerable<User> Users() => users.GetUsers();
    public CollectionFolder[] PhysicalLibraries() => library.GetUserRootFolder().Children.OfType<CollectionFolder>()
        .Where(IsLibrary).OrderBy(folder => folder.Name, StringComparer.OrdinalIgnoreCase).ToArray();

    private static bool IsLibrary(CollectionFolder folder) => folder.CollectionType is CollectionType.movies or CollectionType.tvshows;

    public Scope For(Principal principal)
    {
        var visible = views.GetUserViews(new UserViewQuery { User = principal.User, IncludeExternalContent = false });
        var ids = visible.OfType<CollectionFolder>().Select(folder => folder.Id).ToHashSet();
        // Grouped views can represent several physical libraries, so require a match
        // to the host's grouping preference and an independently visible physical folder.
        var grouped = visible.OfType<UserView>().Where(view => view.DisplayParentId == Guid.Empty)
            .Select(view => view.CollectionType).ToHashSet();
        var blocked = principal.User.GetPreferenceValues<Guid>(PreferenceKind.BlockedMediaFolders).ToHashSet();
        var enabled = principal.User.GetPreferenceValues<Guid>(PreferenceKind.EnabledFolders).ToHashSet();
        var excluded = principal.User.GetPreferenceValues<Guid>(PreferenceKind.MyMediaExcludes).ToHashSet();
        var all = principal.User.HasPermission(PermissionKind.EnableAllFolders);
        var folders = PhysicalLibraries().Where(folder =>
            !blocked.Contains(folder.Id) && !excluded.Contains(folder.Id) && (blocked.Count > 0 || all || enabled.Contains(folder.Id))
            && (ids.Contains(folder.Id) || (grouped.Contains(folder.CollectionType) && principal.User.IsFolderGrouped(folder.Id)))
            && library.GetItemById<CollectionFolder>(folder.Id, principal.User) is not null
            && (principal.Grant.LibraryIds.Length == 0 || principal.Grant.LibraryIds.Contains(folder.Id)))
            .ToDictionary(folder => folder.Id);
        return new Scope(library, principal.User, folders);
    }

    public static string Type(BaseItem item) => item.GetBaseItemKind().ToString();
    public static ItemKey Key(BaseItem item) => new(item.Id, item.Name, Type(item));

    public sealed class Scope(ILibraryManager library, User user, Dictionary<Guid, CollectionFolder> folders)
    {
        public IEnumerable<CollectionFolder> Libraries => folders.Values;
        public CollectionFolder? Library(Guid id) => folders.GetValueOrDefault(id);
        public BaseItem Item(Guid id) => Find(id) ?? throw EditorError.Missing();

        public BaseItem? Find(Guid id)
        {
            var item = id == Guid.Empty ? null : library.GetItemById<BaseItem>(id, user);
            if (item is not (Movie or Series or Season or Episode))
                return null;
            var physical = library.GetCollectionFolders(item);
            // Ambiguous, linked and orphaned membership must not expand a grant.
            return physical.Count == 1 && folders.ContainsKey(physical[0].Id) ? item : null;
        }

        public object Summary(BaseItem item)
        {
            var series = item switch { Season season => season.Series, Episode episode => episode.Series, _ => null };
            var seasonItem = (item as Episode)?.Season;
            return new
            {
                id = item.Id.ToString("N"), name = item.Name, type = Type(item), year = item.ProductionYear,
                seriesName = series is not null && Find(series.Id) is not null ? series.Name : null,
                seasonName = seasonItem is not null && Find(seasonItem.Id) is not null ? seasonItem.Name : null,
                index = item.IndexNumber, parentIndex = item.ParentIndexNumber, hasImage = item.HasImage(ImageType.Primary)
            };
        }

        public object List(Guid? parent, string? search, int start, int limit, BaseItemKind[] kinds, CancellationToken token)
        {
            if (parent is { } libraryId && !folders.ContainsKey(libraryId))
                throw EditorError.Missing();
            if (folders.Count == 0)
                return new { items = Array.Empty<object>(), total = 0, start };

            var items = new List<object>(limit);
            var total = 0;
            const int batch = 256;
            for (var offset = 0; ; offset += batch)
            {
                token.ThrowIfCancellationRequested();
                if (offset >= 250000)
                    throw EditorError.Invalid("Narrow the search or select a library.");
                var query = new InternalItemsQuery(user)
                {
                    ParentId = parent ?? Guid.Empty, Recursive = true, SearchTerm = search,
                    IncludeItemTypes = kinds, StartIndex = offset, Limit = batch, EnableTotalRecordCount = false,
                    OrderBy = [(ItemSortBy.SortName, SortOrder.Ascending), (ItemSortBy.DateCreated, SortOrder.Ascending)]
                };
                var found = library.GetItemList(query, false);
                foreach (var entry in found)
                {
                    var item = Find(entry.Id);
                    if (item is null || (parent is { } id && library.GetCollectionFolders(item)[0].Id != id))
                        continue;
                    if (total >= start && items.Count < limit)
                        items.Add(Summary(item));
                    total++;
                }
                if (found.Count < batch)
                    break;
            }
            return new { items, total, start };
        }

        public object Children(Guid id)
        {
            var item = Item(id);
            if (item is not (Series or Season))
                return new { items = Array.Empty<object>() };
            var query = new InternalItemsQuery(user)
            {
                ParentId = id,
                IncludeItemTypes = [item is Series ? BaseItemKind.Season : BaseItemKind.Episode],
                OrderBy = [(ItemSortBy.IndexNumber, SortOrder.Ascending), (ItemSortBy.SortName, SortOrder.Ascending)],
                EnableTotalRecordCount = false
            };
            return new { items = library.GetItemList(query, false).Select(child => Find(child.Id)).OfType<BaseItem>().Select(Summary).ToArray() };
        }

        public BaseItem[] Descendants(BaseItem item, Scope? second = null)
        {
            if (item is not Folder folder)
                return [];
            var affected = folder.GetRecursiveChildren().DistinctBy(child => child.Id).ToArray();
            if (affected.Length > 22000 || affected.Any(child => Find(child.Id) is null || (second is not null && second.Find(child.Id) is null)))
                throw EditorError.Missing();
            return affected;
        }

        public string? VisibleId(BaseItem? item) => item is not null && Find(item.Id) is not null ? item.Id.ToString("N") : null;
    }
}
