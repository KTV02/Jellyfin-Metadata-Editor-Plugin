using Jellyfin.Data.Enums;
using System.Globalization;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.Providers;

namespace Jellyfin.Plugin.MetadataEditor;

internal sealed record Field(string Label, string Kind, int Min = 0, int Max = 0, int MaxItems = 0,
    bool Required = false, string Help = "", string[]? Options = null);

internal sealed record EditPlan(JsonObject Before, JsonObject After, JsonObject Current, string[] Conflicts,
    JsonArray Diff, string[] Warnings, bool Recursive);

internal sealed class MetadataFields(IProviderManager providers)
{
    private static readonly string[] LockFields =
        ["Cast", "Genres", "ProductionLocations", "Studios", "Tags", "Name", "Overview", "Runtime", "OfficialRating"];
    private static readonly Dictionary<string, Field> All = new(StringComparer.Ordinal)
    {
        ["Name"] = new("Title", "text", Max: 500, Required: true),
        ["OriginalTitle"] = new("Original title", "text", Max: 500),
        ["ForcedSortName"] = new("Sort title", "text", Max: 500, Help: "Leave empty to sort by title"),
        ["Overview"] = new("Description", "textarea", Max: 20000),
        ["PremiereDate"] = new("Release date", "date"),
        ["EndDate"] = new("End date", "date"),
        ["ProductionYear"] = new("Year", "int", 1800, 2200),
        ["CommunityRating"] = new("Community rating", "rating", 0, 10),
        ["Genres"] = new("Genres", "list", Max: 100, MaxItems: 50),
        ["Tags"] = new("Tags", "list", Max: 100, MaxItems: 200),
        ["ParentIndexNumber"] = new("Season number", "int", 0, 9999),
        ["IndexNumber"] = new("Number", "int", 0, 99999, Help: "Season or episode number"),
        ["IndexNumberEnd"] = new("Last episode number", "int", 0, 99999, Help: "Only for multi-episode files"),
        ["ProviderIds.Imdb"] = new("IMDb ID", "provider", Help: "Format tt1234567"),
        ["ProviderIds.Tmdb"] = new("TheMovieDB ID", "provider"),
        ["ProviderIds.Tvdb"] = new("TheTVDB ID", "provider"),
        ["LockedFields"] = new("Locked fields", "enumlist", Help: "Locked fields are not overwritten by refreshes", Options: LockFields),
        ["LockData"] = new("Lock entire item", "bool", Help: "Refreshes will not change this item")
    };

    public Dictionary<string, Field> Schema(BaseItem item)
    {
        var external = providers.GetExternalIdInfos(item).Select(info => info.Key).ToHashSet(StringComparer.OrdinalIgnoreCase);
        return All.Where(pair => pair.Key switch
        {
            "EndDate" => item is Series,
            "ParentIndexNumber" or "IndexNumberEnd" => item is Episode,
            "IndexNumber" => item is Season or Episode,
            var key when key.StartsWith("ProviderIds.", StringComparison.Ordinal) => external.Contains(key[12..]),
            _ => true
        }).ToDictionary();
    }

    private static string? NonEmpty(string? value) => string.IsNullOrEmpty(value) ? null : value;

    public static JsonObject Values(BaseItem item, IEnumerable<string> fields)
    {
        var result = new JsonObject();
        foreach (var field in fields)
        {
            object? value = field switch
            {
                "Name" => item.Name,
                "OriginalTitle" => NonEmpty(item.OriginalTitle),
                "ForcedSortName" => NonEmpty(item.ForcedSortName),
                "Overview" => NonEmpty(item.Overview),
                "PremiereDate" => item.PremiereDate?.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
                "EndDate" => item.EndDate?.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
                "ProductionYear" => item.ProductionYear,
                "CommunityRating" => item.CommunityRating is float rating ? Math.Round(rating, 3) : null,
                "Genres" => item.Genres,
                "Tags" => item.Tags,
                "ParentIndexNumber" => item.ParentIndexNumber,
                "IndexNumber" => item.IndexNumber,
                "IndexNumberEnd" => ((Episode)item).IndexNumberEnd,
                "LockedFields" => LockFields.Where(tag => item.LockedFields.Any(lockField => lockField.ToString() == tag)).ToArray(),
                "LockData" => item.IsLocked,
                var key when key.StartsWith("ProviderIds.", StringComparison.Ordinal) => NonEmpty(item.GetProviderId(key[12..])),
                _ => throw EditorError.Invalid("Unsupported field.")
            };
            result[field] = Api.Value(value);
        }
        return result;
    }

    private static bool Match(string value, string expression) => Regex.IsMatch(value, expression, RegexOptions.CultureInvariant, TimeSpan.FromMilliseconds(100));

    internal static string? ProviderId(string key, JsonNode? value)
    {
        if (value is null || Api.String(value) == "")
            return null;
        var s = Api.String(value)?.Trim() ?? throw EditorError.Invalid("Provider ID must be text.");
        if (!Match(s, key switch
            {
                "Imdb" => @"\Att[0-9]{7,10}\z",
                "Tmdb" or "Tvdb" => @"\A[1-9][0-9]{0,9}\z",
                _ => "(?!)"
            }))
            throw EditorError.Invalid("Invalid provider ID.");
        return s;
    }

    private static bool ContainsControls(string input) =>
        input.Any(c => c is < '\u0009' or '\u000b' or '\u000c' or (> '\u000d' and < '\u0020') or '\u007f'
            or (>= '\u200b' and <= '\u200f') or (>= '\u202a' and <= '\u202e') or (>= '\u2066' and <= '\u2069'));

    private static string Text(JsonNode? value, Field field)
    {
        var s = value is null ? "" : Api.String(value) ?? throw EditorError.Invalid("Expected text.");
        s = s.Normalize().Replace("\r\n", "\n", StringComparison.Ordinal);
        if (ContainsControls(s) || (field.Kind != "textarea" && s.Contains('\n')))
            throw EditorError.Invalid("Text contains unsupported characters.");
        s = s.Trim();
        if (s.Length > field.Max || (s.Length == 0 && field.Required))
            throw EditorError.Invalid("Text length is out of range.");
        return s;
    }

    private static JsonNode? Normalize(string key, Field field, JsonNode? value)
    {
        if (field.Kind is "text" or "textarea")
            return Api.Value(NonEmpty(Text(value, field)));
        if (field.Kind is "list" or "enumlist")
        {
            if (value is not null && value is not JsonArray)
                throw EditorError.Invalid("Expected a list.");
            var entries = (value as JsonArray ?? []).Select(entry => Api.String(entry) ?? throw EditorError.Invalid("List entries must be text."));
            if (field.Kind == "enumlist")
            {
                var requested = entries.ToHashSet(StringComparer.Ordinal);
                if (!requested.IsSubsetOf(LockFields))
                    throw EditorError.Invalid("Unsupported lock field.");
                return Api.Value(LockFields.Where(requested.Contains).ToArray());
            }
            var items = entries.Select(entry => entry.Normalize().Trim()).Where(entry => entry.Length != 0)
                .Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
            if (items.Length > field.MaxItems || items.Any(entry => entry.Length > field.Max || ContainsControls(entry) || entry.Contains('\n')))
                throw EditorError.Invalid("Invalid list entries.");
            return Api.Value(items);
        }
        if (field.Kind == "bool")
            return Api.Value(Api.Bool(value));
        if (value is null || Api.String(value) == "")
            return null;
        if (field.Kind == "date")
        {
            if (!DateTime.TryParseExact(Api.String(value), "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var date)
                || date.Year is < 1800 or > 2200)
                throw EditorError.Invalid("Expected a date in YYYY-MM-DD format.");
            return Api.Value(date.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture));
        }
        if (field.Kind == "provider")
            return Api.Value(ProviderId(key[12..], value));
        if (field.Kind == "int")
        {
            var s = Api.String(value);
            var number = s is not null && Match(s, @"\A[0-9]{1,6}\z") ? int.Parse(s, CultureInfo.InvariantCulture) : Api.Int(value);
            if (number < field.Min || number > field.Max)
                throw EditorError.Invalid("Whole number out of range.");
            return Api.Value(number);
        }
        if (field.Kind == "rating")
        {
            var s = Api.String(value) ?? value.ToJsonString();
            if ((Api.String(value) is not null && !Match(s, @"\A[0-9]{1,2}(\.[0-9]{1,3})?\z"))
                || !double.TryParse(s, NumberStyles.Float, CultureInfo.InvariantCulture, out var rating) || !double.IsFinite(rating)
                || rating is < 0 or > 10)
                throw EditorError.Invalid("Expected a rating between 0 and 10.");
            return Api.Value(Math.Round(rating, 3));
        }
        throw EditorError.Invalid("Unsupported field.");
    }

    public EditPlan PlanProviderValues(BaseItem item, BaseItem? source, Dictionary<string, string>? selectedIds, bool full)
    {
        // Provider results cannot write visibility controls, episode placement,
        // locks, shared relationships or season titles.
        var schema = Schema(item);
        var keys = schema.Keys.Where(key => key.StartsWith("ProviderIds.", StringComparison.Ordinal)
            || key is "OriginalTitle" or "Overview" or "PremiereDate" or "ProductionYear" or "CommunityRating" or "Genres"
            || key == "Name" && item is not Folder).ToArray();
        var previous = Values(item, keys);
        var incoming = source is null ? new JsonObject() : Values(source, keys);
        var before = new JsonObject();
        var after = new JsonObject();
        foreach (var key in keys)
        {
            if (item.LockedFields.Any(field => field.ToString() == key))
                continue;
            var old = previous[key];
            if (!full && old is not null && old is not JsonArray { Count: 0 })
                continue;
            var raw = key.StartsWith("ProviderIds.", StringComparison.Ordinal)
                && selectedIds?.TryGetValue(key[12..], out var id) == true ? Api.Value(id) : incoming[key];
            if (raw is null or JsonArray { Count: 0 } || Api.String(raw) == "")
                continue;
            try
            {
                var value = Normalize(key, schema[key], raw);
                if (value is not null && !JsonNode.DeepEquals(old, value))
                {
                    before[key] = old?.DeepClone();
                    after[key] = value;
                }
            }
            catch (EditorError)
            {
                // An invalid provider value never clears a valid local field.
            }
        }
        return new(before, after, previous, [], [], [], false);
    }

    public EditPlan Plan(BaseItem item, JsonNode? raw)
    {
        var schema = Schema(item);
        if (raw is not JsonObject changes || changes.Count == 0 || changes.Count > All.Count)
            throw EditorError.Invalid("No valid changes supplied.");
        var values = Values(item, schema.Keys);
        var before = new JsonObject();
        var after = new JsonObject();
        var current = new JsonObject();
        var conflicts = new List<string>();
        var diff = new JsonArray();
        foreach (var (name, input) in changes)
        {
            if (!schema.TryGetValue(name, out var field))
                throw EditorError.Invalid("Field is not editable for this item.");
            if (input is not JsonObject change || !change.ContainsKey("to") || change.Any(pair => pair.Key is not ("from" or "to")))
                throw EditorError.Invalid("Change must contain to and optionally from.");
            var old = values[name];
            current[name] = old?.DeepClone();
            if (change.TryGetPropertyValue("from", out var expected) && !JsonNode.DeepEquals(expected, old))
                conflicts.Add(name);
            var next = Normalize(name, field, change["to"]);
            if (JsonNode.DeepEquals(old, next))
                continue;
            before[name] = old?.DeepClone();
            after[name] = next;
            diff.Add(Row(name, field.Label, old, next));
        }
        var recursive = item is Folder && after.Keys().Any(field => field is "Name" or "Tags" or "LockData");
        var warnings = new List<string>();
        if (recursive)
            warnings.Add("This change also affects descendants. Every affected item must be in scope.");
        if (item is Episode && after.Keys().Any(key => key is "IndexNumber" or "ParentIndexNumber" or "IndexNumberEnd"))
            warnings.Add("File names stay the same. Lock the item to keep corrected numbering through refreshes.");
        var first = Api.Int(after.ContainsKey("IndexNumber") ? after["IndexNumber"] : values["IndexNumber"]);
        var last = Api.Int(after.ContainsKey("IndexNumberEnd") ? after["IndexNumberEnd"] : values["IndexNumberEnd"]);
        if (first is not null && last < first && (after.ContainsKey("IndexNumberEnd") || after.ContainsKey("IndexNumber")))
            throw EditorError.Invalid("Last episode number cannot be below the episode number.");
        return new EditPlan(before, after, current, conflicts.ToArray(), diff, warnings.ToArray(), recursive);
    }

    internal static JsonObject Row(string field, string label, JsonNode? from, JsonNode? to) =>
        new() { ["field"] = field, ["label"] = label, ["from"] = from?.DeepClone(), ["to"] = to?.DeepClone() };

    public static JsonObject Changes(JsonObject before, JsonObject after)
    {
        var changes = new JsonObject();
        foreach (var (key, node) in after)
            changes[key] = new JsonObject { ["from"] = before[key]?.DeepClone(), ["to"] = node?.DeepClone() };
        return changes;
    }

    public static bool Protected(EditPlan edit, Settings settings, IEnumerable<string> accountTags)
    {
        if (!edit.After.ContainsKey("Tags"))
            return false;
        var before = Strings(edit.Before["Tags"]).ToHashSet(StringComparer.OrdinalIgnoreCase);
        before.SymmetricExceptWith(Strings(edit.After["Tags"]));
        return before.Overlaps(settings.ProtectedTags.Concat(accountTags));
    }

    private static string[] Strings(JsonNode? node) => node?.AsArray().Select(entry => entry!.GetValue<string>()).ToArray() ?? [];
    private static DateTime? Date(JsonNode? node) => node is null ? null :
        DateTime.SpecifyKind(DateTime.ParseExact(node.GetValue<string>(), "yyyy-MM-dd", CultureInfo.InvariantCulture), DateTimeKind.Utc);

    public static async Task ApplyItem(BaseItem item, EditPlan plan, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        foreach (var (field, node) in plan.After)
        {
            var text = Api.String(node);
            switch (field)
            {
                case "Name": item.Name = text!; break;
                case "OriginalTitle": item.OriginalTitle = text; break;
                case "ForcedSortName": item.ForcedSortName = text; break;
                case "Overview": item.Overview = text; break;
                case "PremiereDate": item.PremiereDate = Date(node); break;
                case "EndDate": item.EndDate = Date(node); break;
                case "ProductionYear": item.ProductionYear = Api.Int(node); break;
                case "CommunityRating": item.CommunityRating = node is null ? null : (float)node.GetValue<double>(); break;
                case "Genres": item.Genres = Strings(node); break;
                case "Tags": item.Tags = Strings(node); break;
                case "ParentIndexNumber": item.ParentIndexNumber = Api.Int(node); break;
                case "IndexNumber": item.IndexNumber = Api.Int(node); break;
                case "IndexNumberEnd": ((Episode)item).IndexNumberEnd = Api.Int(node); break;
                case "LockedFields": item.LockedFields = Strings(node).Select(Enum.Parse<MetadataField>).ToArray(); break;
                case "LockData": item.IsLocked = Api.Bool(node); break;
                default:
                    var key = field[12..];
                    var ids = item.ProviderIds.Where(pair => !pair.Key.Equals(key, StringComparison.OrdinalIgnoreCase))
                        .ToDictionary(StringComparer.OrdinalIgnoreCase);
                    if (text is not null)
                        ids[key] = text;
                    item.ProviderIds = ids;
                    break;
            }
        }
        await Save(item, token);
    }

    public static async Task Apply(BaseItem item, EditPlan plan, BaseItem[] descendants,
        Func<Guid, Task<BaseItem>> authorize, Action dispatch, Action complete, CancellationToken token)
    {
        dispatch();
        await ApplyItem(item, plan, token);
        complete();
        var beforeTags = Strings(plan.Before["Tags"]);
        var afterTags = Strings(plan.After["Tags"]);
        var removed = beforeTags.Except(afterTags, StringComparer.OrdinalIgnoreCase).ToArray();
        var added = afterTags.Except(beforeTags, StringComparer.OrdinalIgnoreCase).ToArray();
        foreach (var descendant in descendants)
        {
            var child = await authorize(descendant.Id);
            token.ThrowIfCancellationRequested();
            var changeName = plan.After.ContainsKey("Name") && !child.IsLocked && !child.LockedFields.Contains(MetadataField.Name)
                && (item is Series && child is IHasSeries || item is Season && child is Episode);
            var tags = plan.After.ContainsKey("Tags") && !child.IsLocked && !child.LockedFields.Contains(MetadataField.Tags)
                ? child.Tags.Except(removed, StringComparer.OrdinalIgnoreCase).Concat(added).Distinct(StringComparer.OrdinalIgnoreCase).ToArray()
                : child.Tags;
            var changeLock = plan.After.ContainsKey("LockData") && child.IsLocked != item.IsLocked;
            if (!changeName && !changeLock && child.Tags.SequenceEqual(tags))
                continue;
            dispatch();
            if (changeName && item is Series && child is IHasSeries hasSeries)
                hasSeries.SeriesName = item.Name;
            if (changeName && item is Season && child is Episode episode)
                episode.SeasonName = item.Name;
            child.Tags = tags;
            if (changeLock)
                child.IsLocked = item.IsLocked;
            await Save(child, token);
            complete();
        }
    }

    internal static async Task Save(BaseItem item, CancellationToken token)
    {
        item.OnMetadataChanged();
        await item.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, token);
    }
}

internal static class JsonObjectExtensions
{
    public static IEnumerable<string> Keys(this JsonObject value) => value.Select(pair => pair.Key);
}
