using System.Security.Cryptography;
using System.Text.Json.Nodes;
using Jellyfin.Data;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.Providers;

namespace Jellyfin.Plugin.MetadataEditor;

internal sealed record CommandData(string Operation, JsonObject Payload, string Reason, string? Blob = null);
internal sealed record Effect(string Status, JsonObject? Before = null, JsonObject? After = null, JsonObject? Detail = null,
    long? Reverts = null, string? Blob = null);
internal sealed record CommandResult(int HttpStatus, object Value);

internal sealed class EditorCommands(EditorAccess access, EditorState state, MetadataFields fields, ProviderOperations providers)
{
    internal static readonly string[] Operations = ["update", "identify", "refresh", "refresh_bulk", "image_upload",
        "image_remote", "image_delete", "revert"];
    private readonly Budget _writes = new(60, TimeSpan.FromMinutes(1));
    private readonly Budget _uploads = new(10, TimeSpan.FromMinutes(10));
    private readonly Budget _bulkGlobal = new(4, TimeSpan.FromHours(1));
    private readonly Dictionary<Guid, DateTimeOffset> _lastBulk = new();

    internal static bool Review(Principal principal, string operation, bool protectedChange = false) =>
        !principal.Grant.CanReview && (principal.Grant.ReviewRequired || protectedChange || EditorAccess.Settings.ReviewOperations.Contains(operation)
            || operation is "identify" or "refresh" or "refresh_bulk");

    internal static void RequireEditor(Principal principal)
    {
        if (!principal.Grant.CanEdit)
            throw EditorError.Forbidden();
    }

    public void LimitUpload(Principal principal)
    {
        if (!_uploads.Take(principal.User.Id.ToString("N")))
            throw EditorSessions.RateLimited();
    }

    private IEnumerable<string> AccountTags() => access.Users().SelectMany(user =>
        user.GetPreference(PreferenceKind.BlockedTags).Concat(user.GetPreference(PreferenceKind.AllowedTags)));

    public object Preview(Principal principal, Guid id, JsonObject input)
    {
        RequireEditor(principal);
        var scope = access.For(principal);
        var item = scope.Item(id);
        ProviderOperations.RequireSupported(item, "update");
        var plan = fields.Plan(item, input["changes"]);
        if (plan.Recursive)
            foreach (var child in scope.Descendants(item))
                ProviderOperations.RequireSupported(child, "update");
        return new { diff = plan.Diff, warnings = plan.Warnings, conflicts = plan.Conflicts, current = plan.Current,
            reviewRequired = Review(principal, "update", MetadataFields.Protected(plan, EditorAccess.Settings, AccountTags())) };
    }

    public async Task<CommandResult> Submit(Func<Task<Principal>> live, Guid id, string operation, JsonObject input,
        string? correlation, Candidate? candidate = null, Picture? upload = null, CancellationToken token = default)
    {
        if (!await state.Mutation.WaitAsync(0, token))
            throw EditorSessions.RateLimited();
        try
        {
            var principal = await live();
            RequireEditor(principal);
            var scope = access.For(principal);
            var item = scope.Item(id);
            ProviderOperations.RequireSupported(item, operation);
            if (!_writes.Take(principal.User.Id.ToString("N")))
                throw EditorSessions.RateLimited();
            var reason = Api.Text(input["reason"], 500);
            var payload = new JsonObject();
            var summary = new JsonArray();
            var sensitive = false;
            switch (operation)
            {
                case "update":
                    var plan = CheckedEdit(item, input["changes"], scope);
                    payload["changes"] = MetadataFields.Changes(plan.Before, plan.After);
                    payload["affected"] = Affected(scope, item, plan.Recursive);
                    summary = plan.Diff;
                    if (payload["affected"] is JsonArray targets)
                        summary.Add(MetadataFields.Row("descendants", "Descendant records checked", null, Api.Value(targets.Count)));
                    sensitive = MetadataFields.Protected(plan, EditorAccess.Settings, AccountTags());
                    break;
                case "identify":
                    if (candidate is not { Kind: "identify" } || candidate.Item != id)
                        throw EditorError.Invalid("Search again and select a result.");
                    payload["candidate"] = candidate.Payload.DeepClone();
                    payload["replace_images"] = RequiredBool(input, "replaceImages");
                    summary.Add(MetadataFields.Row("identify", "Identify as", Api.Value(item.Name), candidate.Payload["name"]));
                    summary.Add(MetadataFields.Row("year", "Result year", null, candidate.Payload["year"]));
                    summary.Add(MetadataFields.Row("provider", "Search provider", null, candidate.Payload["provider"]));
                    foreach (var (provider, value) in candidate.Payload["providerIds"]!.AsObject())
                        summary.Add(MetadataFields.Row("id_" + provider, provider + " ID", null, value));
                    AddRefreshSummary(payload, summary, full: true, episodes: 0);
                    break;
                case "refresh":
                    payload["full"] = RequiredBool(input, "full");
                    payload["replace_images"] = RequiredBool(input, "replaceImages");
                    var bulk = item is Folder;
                    if (bulk)
                    {
                        var affected = scope.Descendants(item);
                        foreach (var child in affected)
                            ProviderOperations.RequireSupported(child, "refresh");
                        var count = affected.Count(child => child is Episode);
                        if (count > EditorAccess.Settings.BulkMaxEpisodes)
                            throw EditorError.Invalid("This refresh exceeds the configured episode limit.");
                        if (!string.Equals(Api.Text(input["confirm"], 500), item.Name.Trim(), StringComparison.OrdinalIgnoreCase))
                            throw new EditorError(428, "confirmation_required", $"Type the name to confirm a refresh of {count} episodes.",
                                new { episodes = count, confirmName = item.Name });
                        operation = "refresh_bulk";
                        payload["confirmed_name"] = item.Name;
                        payload["episodes"] = count;
                        payload["affected"] = Affected(affected);
                    }
                    AddRefreshSummary(payload, summary, Api.Bool(payload["full"]), Api.Int(payload["episodes"]) ?? 0);
                    break;
                case "image_remote":
                case "image_upload":
                case "image_delete":
                    if (operation == "image_remote" && (candidate is not { Kind: "image_remote" } || candidate.Item != id))
                        throw EditorError.Invalid("Search again and select a result.");
                    var type = ProviderOperations.ImageKind(Api.String(candidate?.Payload["type"] ?? input["type"]) ?? "");
                    var index = ProviderOperations.ImageIndex(type, Api.Int(input["index"]));
                    if (operation == "image_delete" && index is null)
                        throw EditorError.Invalid("Choose a backdrop.");
                    payload["type"] = type.ToString();
                    payload["index"] = index;
                    payload["fingerprint"] = ImageFingerprint(item, type, index, operation == "image_delete");
                    if (operation == "image_remote")
                    {
                        var url = Api.String(candidate!.Payload["url"]);
                        if (!Uri.TryCreate(url, UriKind.Absolute, out var source))
                            throw EditorError.Invalid("Search again and select a result.");
                        upload = await providers.Download(url, null, token);
                        principal = await live();
                        RequireEditor(principal);
                        ProviderOperations.RequireSupported(access.For(principal).Item(id), operation);
                        summary.Add(MetadataFields.Row("sourceHost", "Artwork source host", null, Api.Value(source.Host)));
                    }
                    if (operation != "image_delete")
                    {
                        if (upload is null)
                            throw EditorError.Invalid("Artwork attachment is missing.");
                        payload["mime"] = upload.Mime;
                    }
                    summary.Add(MetadataFields.Row("image", "Artwork", null, Api.Value($"{operation[6..]} {type}")));
                    summary.Add(MetadataFields.Row("slot", "Artwork slot", null, Api.Value(index is null ? "Append" : $"#{index.Value + 1}")));
                    if (upload is not null)
                        summary.Add(MetadataFields.Row("attachment", "Upload", null, Api.Value($"{upload.Mime}, {upload.Bytes.Length} bytes")));
                    break;
                case "revert":
                    var original = EntryForUndo(id, input["audit"]!.GetValue<long>());
                    payload["audit"] = (long)original["id"]!;
                    payload["confirm"] = Api.Bool(input["confirm"]);
                    sensitive = CheckUndo(principal, item, original, payload, out var undoPlan);
                    if (undoPlan is not null)
                    {
                        payload["changes"] = MetadataFields.Changes(undoPlan.Before, undoPlan.After);
                        summary = undoPlan.Diff;
                    }
                    else if (StoredObject(original, "detail") is { } imageDetail)
                    {
                        summary.Add(MetadataFields.Row("image", "Restore artwork", null, imageDetail["type"]));
                        summary.Add(MetadataFields.Row("slot", "Artwork slot", null,
                            Api.Value((string)original["action"]! == "image_delete" && Api.String(imageDetail["type"]) == "Backdrop"
                                ? "Append" : $"#{(Api.Int(imageDetail["index"]) ?? 0) + 1}")));
                    }
                    summary.Add(MetadataFields.Row("revert", "Revert change", null, Api.Value("#" + original["id"])));
                    break;
                default:
                    throw EditorError.Invalid("Unsupported operation.");
            }

            payload["effect_version"] = 1;
            var command = new CommandData(operation, payload, reason);
            if (Review(principal, operation, sensitive))
            {
                payload["strict_identity"] = principal.AuthenticatedTailnetLogin is not null;
                if (principal.AuthenticatedTailnetLogin is { } login)
                    payload["requester_tailnet_login"] = login;
                var requestId = state.Queue(principal, EditorAccess.Key(item), command, summary, upload, correlation);
                return new(202, new { status = "pending_review", requestId });
            }
            return await Execute(command, id, live, principal.User.Id, null, null, correlation, upload, token);
        }
        finally
        {
            state.Mutation.Release();
        }
    }

    private static void AddRefreshSummary(JsonObject payload, JsonArray summary, bool full, int episodes)
    {
        summary.Add(MetadataFields.Row("refresh", "Metadata mode", null,
            Api.Value(full ? "Replace supported unlocked fields with available provider values" : "Fill missing supported fields from providers")));
        summary.Add(MetadataFields.Row("replaceImages", "Replace existing primary artwork", null, Api.Value(Api.Bool(payload["replace_images"]))));
        summary.Add(MetadataFields.Row("scope", "Provider scope", null,
            Api.Value("Configured remote providers, supported metadata fields and primary artwork")));
        if (payload.ContainsKey("episodes"))
            summary.Add(MetadataFields.Row("episodes", "Episodes to refresh", null, Api.Value(episodes)));
        if (payload["affected"] is JsonArray targets)
            summary.Add(MetadataFields.Row("descendants", "Descendant records to refresh", null, Api.Value(targets.Count)));
    }

    private EditPlan CheckedEdit(BaseItem item, JsonNode? raw, EditorAccess.Scope scope, EditorAccess.Scope? second = null)
    {
        var plan = fields.Plan(item, raw);
        if (plan.Conflicts.Length != 0)
            throw new EditorError(409, "conflict", "This item was changed by someone else. Review the current values.",
                new { conflicts = plan.Conflicts, current = plan.Current });
        if (plan.After.Count == 0)
            throw new EditorError(400, "no_changes", "There are no changes to save.");
        if (plan.Recursive)
            foreach (var child in scope.Descendants(item, second))
                ProviderOperations.RequireSupported(child, "update");
        return plan;
    }

    private static JsonNode? Affected(EditorAccess.Scope scope, BaseItem item, bool recursive) =>
        recursive ? Affected(scope.Descendants(item)) : null;

    private static JsonNode? Affected(IEnumerable<BaseItem> descendants) =>
        Api.Value(descendants.Select(child => child.Id.ToString("N")).Order(StringComparer.Ordinal).ToArray());

    private static void FreshAffected(CommandData command, BaseItem[] actual)
    {
        if (!JsonNode.DeepEquals(command.Payload["affected"], Affected(actual)))
            throw Conflict("The affected items changed. Submit a new request.");
    }

    private static bool RequiredBool(JsonObject input, string field) =>
        input[field] is not null ? Api.Bool(input[field]) : throw EditorError.Invalid("Invalid options.");

    private const int LocalImageLimit = 50 * 1024 * 1024;

    private static string? ImageFingerprint(BaseItem item, ImageType type, int? index, bool required)
    {
        if (index is null)
            return null;
        if (item.GetImageInfo(type, index.Value) is null)
        {
            if (required || type == ImageType.Backdrop)
                throw EditorError.Missing();
            return null;
        }
        var bytes = ProviderOperations.ReadLocal(item, type, index.Value, LocalImageLimit)
            ?? throw EditorError.Invalid("The current artwork cannot be safely backed up.");
        return Convert.ToHexStringLower(SHA256.HashData(bytes));
    }

    private Dictionary<string, object?> EntryForUndo(Guid item, long audit)
    {
        var entry = state.Entry(audit);
        if (entry is null || !Guid.TryParse((string?)entry["item_id"], out var target) || target != item)
            throw EditorError.Missing();
        if (!CanUndo(entry))
            throw Conflict("This change cannot be reverted.");
        return entry;
    }

    private static JsonObject? StoredObject(Dictionary<string, object?> row, string column) =>
        row[column] is string text ? JsonNode.Parse(text)?.AsObject() : null;

    internal static bool CanUndo(Dictionary<string, object?> row)
    {
        if ((long)row["reverted"]! != 0 || (string)row["outcome"]! is not ("applied" or "applied_with_differences" or "queued"))
            return false;
        var operation = (string)row["action"]!;
        var detail = StoredObject(row, "detail");
        if (Api.Bool(detail?["recursive"]) || (row["item_type"] is "Series" or "Season"
            && (operation == "identify" || StoredObject(row, "before")?.Keys().Any(key => key is "Name" or "Tags" or "LockData") == true)))
            return false;
        return operation switch
        {
            "image_upload" or "image_delete" or "image_remote" => row["artwork_blob"] is string && detail?["imageFingerprintKnown"] is not null,
            "update" or "revert" => row["before"] is string && row["after"] is string,
            "refresh" or "identify" => row["before"] is string,
            _ => false
        };
    }

    private bool CheckUndo(Principal principal, BaseItem item, Dictionary<string, object?> original, JsonObject payload, out EditPlan? plan)
    {
        plan = null;
        var operation = (string)original["action"]!;
        if (operation.StartsWith("image_", StringComparison.Ordinal))
        {
            if (state.Blob((string?)original["artwork_blob"]) is null)
                throw new EditorError(410, "backup_gone", "The artwork backup is unavailable.");
            var detail = StoredObject(original, "detail")!;
            var type = ProviderOperations.ImageKind(Api.String(detail["type"]) ?? "");
            var index = Api.Int(detail["index"]);
            if (operation == "image_delete" && type == ImageType.Backdrop)
                return false; // Restoring a deleted backdrop appends; it cannot overwrite a shifted index.
            if (ImageFingerprint(item, type, index, false) != Api.String(detail["imageFingerprint"]))
                throw Conflict("The current artwork has changed.");
            return false;
        }
        var before = StoredObject(original, "before")!;
        var after = StoredObject(original, "after");
        if (operation is "identify" or "refresh")
        {
            if (!Api.Bool(payload["confirm"]))
                throw new EditorError(428, "confirmation_required", "Confirm restoring the metadata from before the provider operation.");
            if (after is null)
                after = MetadataFields.Values(item, fields.Schema(item).Keys);
        }
        if (after is null)
            throw Conflict("This change cannot be reverted.");
        var permitted = fields.Schema(item);
        var retained = new JsonObject();
        foreach (var (field, value) in before.Where(pair => permitted.ContainsKey(pair.Key) && after.ContainsKey(pair.Key)))
            retained[field] = value?.DeepClone();
        var scope = access.For(principal);
        plan = CheckedEdit(item, MetadataFields.Changes(after, retained), scope);
        if (plan.Recursive)
            throw Conflict("Restoring a recursive metadata change requires a native backup.");
        return MetadataFields.Protected(plan, EditorAccess.Settings, AccountTags());
    }

    private static bool MatchesIngressPolicy(JsonObject payload, Grant? grant)
    {
        var strict = EditorAccess.Settings.RequireTailnetIdentity;
        if (Api.Bool(payload["strict_identity"]) != strict)
            return false;
        return !strict || Api.String(payload["requester_tailnet_login"]) is { } login
            && grant is not null && grant.TailnetLogins.Contains(login, StringComparer.OrdinalIgnoreCase);
    }

    private bool NeedsResubmission(ChangeRequest row, long legacyMax) => row.Id <= legacyMax
        || Api.Int(row.Payload["effect_version"]) != 1
        || !MatchesIngressPolicy(row.Payload, EditorAccess.Settings.RequireTailnetIdentity ? state.Grant(row.RequesterId) : null);

    private static EditorError ResubmitForIngress() =>
        Conflict("This request no longer meets the current approval or ingress policy. Withdraw or reject it and submit a new request.");

    private static void CheckUndoSnapshot(EditPlan? plan, JsonObject payload)
    {
        if (plan is not null && !JsonNode.DeepEquals(payload["changes"], MetadataFields.Changes(plan.Before, plan.After)))
            throw Conflict("The metadata to restore has changed. Submit a new request.");
    }

    public async Task<CommandResult> Decide(Func<Task<Principal>> live, long id, bool approve, string note, string? correlation, CancellationToken token)
    {
        if (!await state.Mutation.WaitAsync(0, token))
            throw EditorSessions.RateLimited();
        try
        {
            var actor = await live();
            var request = state.Request(id) ?? throw EditorError.Missing();
            var mine = request.RequesterId == actor.User.Id;
            if (!mine && !actor.Grant.CanReview)
                throw EditorError.Missing();
            var actorScope = access.For(actor);
            actorScope.Item(request.ItemId);
            if (!CanSeeAffected(actorScope, request))
                throw EditorError.Missing();
            if (request.Status != "pending")
                throw Conflict("Request already decided.");
            if (!approve)
            {
                state.CloseRequest(request, actor, "rejected", mine ? "Withdrawn." : note, correlation);
                return new(200, new { status = "rejected", requestId = id });
            }
            if (mine || !actor.Grant.CanReview)
                throw EditorError.Forbidden();

            if (NeedsResubmission(request, state.LegacyRequestMax()))
                throw ResubmitForIngress();
            var requester = access.Resolve(request.RequesterId);
            if (requester is null || !requester.Grant.CanEdit || access.For(requester).Find(request.ItemId) is null)
            {
                state.CloseRequest(request, actor, "failed", "The requester no longer has access.", correlation);
                throw EditorError.Missing();
            }
            var command = new CommandData(request.Operation, request.Payload, request.Reason, request.Blob);
            try
            {
                return await Execute(command, request.ItemId, live, actor.User.Id, request, note, correlation, null, token);
            }
            catch (EditorError error) when (error.Code != "busy" && error.Status is 400 or 404 or 409 or 410 or 428)
            {
                // Some errors happen after an intent has been finished. Preserve that outcome.
                if (state.Request(id)?.Status == "pending")
                    state.CloseRequest(request, actor, error.Status == 409 ? "conflict" : "failed", "Request no longer applies safely.", correlation);
                throw;
            }
        }
        finally
        {
            state.Mutation.Release();
        }
    }

    private async Task<CommandResult> Execute(CommandData command, Guid id, Func<Task<Principal>> live,
        Guid actorId, ChangeRequest? request, string? decisionNote, string? correlation, Picture? upload, CancellationToken requestToken)
    {
        using var operation = state.ActiveOperation(actorId, request?.RequesterId ?? actorId, requestToken);
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(operation.Token);
        deadline.CancelAfter(TimeSpan.FromMinutes(20));
        var token = deadline.Token;
        var actor = await live();
        var requester = request is null ? actor : access.Resolve(request.RequesterId) ?? throw EditorError.Missing();
        var reviewer = request is null ? null : actor;
        if (reviewer is not null && (!reviewer.Grant.CanReview || reviewer.User.Id == requester.User.Id))
            throw EditorError.Forbidden();
        if (request is not null && !MatchesIngressPolicy(request.Payload, requester.Grant))
            throw ResubmitForIngress();
        RequireEditor(requester);
        var scope = access.For(requester);
        var reviewScope = reviewer is null ? null : access.For(reviewer);
        var item = scope.Item(id);
        reviewScope?.Item(id);
        var payload = command.Payload;
        var scopeOperation = command.Operation == "refresh_bulk" ? "refresh" : command.Operation;
        ProviderOperations.RequireSupported(item, scopeOperation);
        var key = EditorAccess.Key(item);
        EditPlan? edit = null;
        var descendants = Array.Empty<BaseItem>();
        Picture? picture = null;
        ImageType imageType = default;
        int? imageIndex = null;
        string? backup = null;
        string? fingerprint = null;
        JsonObject? snapshot = null;
        RemoteSearchResult? identify = null;
        var full = false;
        var replace = false;
        long? reverts = null;
        var detail = new JsonObject();
        if (decisionNote is not null)
            detail["decisionNote"] = decisionNote;
        var protectedChange = false;

        switch (command.Operation)
        {
            case "update":
                edit = CheckedEdit(item, payload["changes"], scope, reviewScope);
                if (edit.Recursive)
                {
                    descendants = scope.Descendants(item, reviewScope);
                    FreshAffected(command, descendants);
                }
                protectedChange = MetadataFields.Protected(edit, EditorAccess.Settings, AccountTags());
                break;
            case "identify":
            case "refresh":
            case "refresh_bulk":
                var isIdentify = command.Operation == "identify";
                if (isIdentify && item is not Movie || command.Operation == "refresh_bulk" && item is not Season
                    || command.Operation == "refresh" && item is Folder)
                    throw EditorError.Missing();
                if (item is Folder)
                {
                    descendants = scope.Descendants(item, reviewScope);
                    FreshAffected(command, descendants);
                    foreach (var child in descendants)
                        ProviderOperations.RequireSupported(child, "refresh");
                    var episodes = descendants.Count(child => child is Episode);
                    if (episodes > EditorAccess.Settings.BulkMaxEpisodes || Api.String(payload["confirmed_name"]) != item.Name
                        || Api.Int(payload["episodes"]) != episodes)
                        throw Conflict("The series or season changed. Submit a new request.");
                    CheckBulk(requester.User.Id);
                }
                full = isIdentify || RequiredBool(payload, "full");
                replace = RequiredBool(payload, "replace_images");
                if (isIdentify)
                {
                    if (payload["candidate"] is not JsonObject chosen || chosen["providerIds"] is not JsonObject providerIds || providerIds.Count == 0)
                        throw EditorError.Invalid("This identification needs a new search.");
                    var schema = fields.Schema(item);
                    var ids = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                    foreach (var (provider, raw) in providerIds)
                    {
                        if (!schema.ContainsKey("ProviderIds." + provider) || MetadataFields.ProviderId(provider, raw) is not { } valid)
                            throw EditorError.Invalid("Provider ID is no longer supported.");
                        ids.Add(provider, valid);
                    }
                    identify = new RemoteSearchResult { Name = Api.Text(chosen["name"], 300), ProductionYear = Api.Int(chosen["year"]),
                        ProviderIds = ids, SearchProviderName = Api.Text(chosen["provider"], 60) };
                    detail["providerIds"] = Api.Value(ids);
                    detail["provider"] = identify.SearchProviderName;
                }
                snapshot = MetadataFields.Values(item, fields.Schema(item).Keys);
                detail["full"] = full;
                detail["replaceImages"] = replace;
                break;
            case "image_upload":
            case "image_remote":
            case "image_delete":
                imageType = ProviderOperations.ImageKind(Api.String(payload["type"]) ?? "");
                imageIndex = ProviderOperations.ImageIndex(imageType, Api.Int(payload["index"]));
                if (command.Operation == "image_delete" && imageIndex is null)
                    throw EditorError.Invalid("Choose a backdrop.");
                if (!payload.ContainsKey("fingerprint"))
                    throw Conflict("This artwork request must be submitted again.");
                if (command.Operation is "image_upload" or "image_remote")
                {
                    picture = upload;
                    if (picture is null)
                    {
                        var bytes = state.Blob(command.Blob, EditorAccess.Settings.UploadMaxBytes)
                            ?? throw new EditorError(410, "backup_gone", "The queued upload is unavailable.");
                        picture = ProviderOperations.Clean(bytes, Api.String(payload["mime"]), null, EditorAccess.Settings.UploadMaxBytes) with { Bytes = bytes };
                    }
                }
                break;
            case "revert":
                if (payload["audit"] is not JsonValue undoId || !undoId.TryGetValue<long>(out var originalId))
                    throw EditorError.Invalid("This undo needs a new submission.");
                var original = EntryForUndo(id, originalId);
                protectedChange = CheckUndo(requester, item, original, payload, out edit);
                reverts = originalId;
                CheckUndoSnapshot(edit, payload);
                if (edit is null)
                {
                    var oldDetail = StoredObject(original, "detail")!;
                    imageType = ProviderOperations.ImageKind(Api.String(oldDetail["type"]) ?? "");
                    imageIndex = ProviderOperations.ImageIndex(imageType, Api.Int(oldDetail["index"]));
                    if ((string)original["action"]! == "image_delete" && imageType == ImageType.Backdrop)
                        imageIndex = null;
                    var bytes = state.Blob((string?)original["artwork_blob"])
                        ?? throw new EditorError(410, "backup_gone", "The artwork backup is unavailable.");
                    picture = ProviderOperations.Clean(bytes, null, null, LocalImageLimit, local: true);
                    if (picture.Mime != "image/png" || bytes.AsSpan().StartsWith(new byte[] { 137, 80, 78, 71 }))
                        picture = picture with { Bytes = bytes };
                }
                break;
            default:
                throw EditorError.Invalid("Submit this operation again.");
        }

        if (request is null && Review(requester, command.Operation, protectedChange))
            throw Conflict("Review is now required. Submit again.");
        var finalActor = await live();
        var finalRequester = request is null ? finalActor : access.Resolve(request.RequesterId) ?? throw EditorError.Missing();
        RequireEditor(finalRequester);
        if (request is not null && (!finalActor.Grant.CanReview || finalActor.User.Id == finalRequester.User.Id))
            throw EditorError.Forbidden();
        if (request is not null && !MatchesIngressPolicy(request.Payload, finalRequester.Grant))
            throw ResubmitForIngress();
        var currentScope = access.For(finalRequester);
        var currentReviewer = request is null ? null : access.For(finalActor);
        item = currentScope.Item(id);
        currentReviewer?.Item(id);
        ProviderOperations.RequireSupported(item, scopeOperation);

        if (edit is not null)
        {
            edit = CheckedEdit(item, MetadataFields.Changes(edit.Before, edit.After), currentScope, currentReviewer);
            protectedChange = MetadataFields.Protected(edit, EditorAccess.Settings, AccountTags());
            if (edit.Recursive)
            {
                descendants = currentScope.Descendants(item, currentReviewer);
                FreshAffected(command, descendants);
            }
        }
        if (request is null && Review(finalRequester, command.Operation, protectedChange))
            throw Conflict("Review is now required. Submit again.");
        if (command.Operation == "refresh_bulk")
        {
            descendants = currentScope.Descendants(item, currentReviewer);
            FreshAffected(command, descendants);
            foreach (var child in descendants)
                ProviderOperations.RequireSupported(child, "refresh");
            if (Api.String(payload["confirmed_name"]) != item.Name || descendants.Count(child => child is Episode) > EditorAccess.Settings.BulkMaxEpisodes)
                throw Conflict("The series or season changed. Submit a new request.");
            CheckBulk(finalRequester.User.Id);
        }
        if (command.Operation.StartsWith("image_", StringComparison.Ordinal))
        {
            var deleting = command.Operation == "image_delete";
            fingerprint = ImageFingerprint(item, imageType, imageIndex, deleting);
            if (fingerprint != Api.String(payload["fingerprint"]))
                throw Conflict("The artwork changed after submission.");
            if (fingerprint is not null)
            {
                var previous = ProviderOperations.ReadLocal(item, imageType, imageIndex!.Value, LocalImageLimit)
                    ?? throw Conflict("The previous artwork is unavailable.");
                if (Convert.ToHexStringLower(SHA256.HashData(previous)) != fingerprint)
                    throw Conflict("The artwork changed after submission.");
                var originalPicture = ProviderOperations.Clean(previous, null, null, LocalImageLimit);
                backup = state.SaveBlob(previous, originalPicture.Extension);
            }
        }
        if (command.Operation == "revert")
        {
            CheckUndo(finalRequester, item, EntryForUndo(id, reverts!.Value), payload, out var currentUndo);
            CheckUndoSnapshot(currentUndo, payload);
        }

        if (snapshot is not null)
            snapshot = MetadataFields.Values(item, fields.Schema(item).Keys);
        token.ThrowIfCancellationRequested();
        var intent = state.Start(finalRequester, key, command, request, request is null ? null : finalActor, backup);
        var started = 0;
        var completed = 0;
        void Dispatch()
        {
            token.ThrowIfCancellationRequested();
            state.Progress(intent, ++started, completed);
            token.ThrowIfCancellationRequested();
        }
        void Complete() => state.Progress(intent, started, ++completed);

        async Task<BaseItem> AuthorizedTarget(Guid target)
        {
            token.ThrowIfCancellationRequested();
            var current = await live();
            var currentRequester = request is null ? current : access.Resolve(request.RequesterId) ?? throw EditorError.Missing();
            RequireEditor(currentRequester);
            if (request is not null)
            {
                if (!current.Grant.CanReview || current.User.Id == currentRequester.User.Id
                    || !MatchesIngressPolicy(request.Payload, currentRequester.Grant))
                    throw EditorError.Forbidden();
                access.For(current).Item(target);
            }
            else if (Review(currentRequester, command.Operation,
                edit is null ? protectedChange : MetadataFields.Protected(edit, EditorAccess.Settings, AccountTags())))
                throw EditorError.Forbidden();
            var allowed = access.For(currentRequester).Item(target);
            if (target != id && !allowed.GetParents().Any(parent => parent.Id == id))
                throw Conflict("An affected item moved. Submit a new request.");
            ProviderOperations.RequireSupported(allowed, target == id ? scopeOperation : snapshot is null ? "update" : "refresh");
            token.ThrowIfCancellationRequested();
            return allowed;
        }

        Effect effect;
        try
        {
            var recursive = descendants.Length > 0 || edit?.Recursive == true || command.Operation == "refresh_bulk";
            if (recursive)
                detail["recursive"] = true;
            if (edit is not null)
            {
                item = await AuthorizedTarget(id);
                if (!JsonNode.DeepEquals(edit.Before, MetadataFields.Values(item, edit.Before.Keys())))
                    throw Conflict("The metadata changed before it could be saved.");
                await MetadataFields.Apply(item, edit, descendants, AuthorizedTarget, Dispatch, Complete, token);
                var saved = currentScope.Find(id);
                var after = saved is null ? null : MetadataFields.Values(saved, edit.After.Keys());
                var status = JsonNode.DeepEquals(after, edit.After) ? "applied" : "applied_with_differences";
                effect = new(status, edit.Before, after, detail, reverts);
            }
            else if (snapshot is not null)
            {
                if (command.Operation == "refresh_bulk")
                {
                    _bulkGlobal.Take("*");
                    _lastBulk[requester.User.Id] = DateTimeOffset.UtcNow;
                }
                ProviderEffect? root = null;
                foreach (var target in new[] { id }.Concat(descendants.Select(child => child.Id)))
                {
                    var current = await AuthorizedTarget(target);
                    Dispatch();
                    var result = await providers.Refresh(current, full, replace, target == id ? identify : null,
                        () => AuthorizedTarget(target), token);
                    if (target == id)
                        root = result;
                    Complete();
                }
                var saved = currentScope.Find(id);
                var after = saved is null || root?.Edit is null ? null : MetadataFields.Values(saved, root.Edit.After.Keys());
                var mismatchedId = identify is not null && (root?.FoundMetadata != true || saved is null
                    || identify.ProviderIds.Any(pair => saved.GetProviderId(pair.Key) != pair.Value));
                effect = new(mismatchedId ? "applied_with_differences" : "applied", root?.Edit?.Before, after, detail);
            }
            else if (command.Operation == "image_delete")
            {
                item = await AuthorizedTarget(id);
                Dispatch();
                await item.DeleteImageAsync(imageType, imageIndex!.Value);
                Complete();
                detail["type"] = imageType.ToString();
                detail["index"] = imageIndex;
                detail["imageFingerprintKnown"] = true;
                effect = new("applied", Detail: detail, Blob: backup);
            }
            else if (picture is not null)
            {
                item = await AuthorizedTarget(id);
                Dispatch();
                await providers.Save(item, picture, imageType, imageIndex, token);
                Complete();
                detail["type"] = imageType.ToString();
                detail["index"] = imageIndex;
                detail["imageFingerprintKnown"] = true;
                detail["imageFingerprint"] = ImageFingerprint(item, imageType, imageIndex, false);
                effect = new("applied", Detail: detail, Reverts: reverts, Blob: backup);
            }
            else
                throw EditorError.Invalid("No effect to apply.");
        }
        catch (Exception error)
        {
            detail["startedItems"] = started;
            detail["completedItems"] = completed;
            var interrupted = token.IsCancellationRequested || error is EditorError { Status: 401 or 403 or 404 };
            var outcome = started > 0 ? "partial" : interrupted ? "interrupted" : "failed";
            var failedAudit = state.Finish(intent, finalRequester, key, command,
                new Effect(outcome, edit?.Before ?? snapshot, Detail: detail, Blob: started > 0 ? backup : null),
                request, request is null ? null : finalActor, correlation);
            if (error is EditorError && started == 0)
                throw;
            throw new EditorError(interrupted ? 409 : 502, interrupted ? "interrupted" : "jellyfin_rejected",
                started > 0 ? "The operation stopped after a write started. Inspect Jellyfin and review the audit before resubmitting."
                : "The operation stopped before a write started.", new { auditId = failedAudit, status = outcome });
        }
        detail["startedItems"] = started;
        detail["completedItems"] = completed;
        var auditId = state.Finish(intent, finalRequester, key, command, effect, request, request is null ? null : finalActor, correlation);
        var differences = edit?.After.Where(pair => !JsonNode.DeepEquals(effect.After?[pair.Key], pair.Value))
            .Select(pair => pair.Key).ToArray() ?? [];
        return new(200, new { status = effect.Status, auditId, requestId = request?.Id, after = effect.After, differences });
    }

    private void CheckBulk(Guid user)
    {
        var settings = EditorAccess.Settings;
        if (settings.BulkRefuseWhileTranscoding && providers.Transcoding())
            throw new EditorError(409, "busy", "Jellyfin is transcoding for a viewer. Try again later.");
        var now = DateTimeOffset.UtcNow;
        foreach (var id in _lastBulk.Where(pair => pair.Value.AddSeconds(settings.BulkCooldownSeconds) <= now).Select(pair => pair.Key).ToArray())
            _lastBulk.Remove(id);
        if (_lastBulk.ContainsKey(user) || !_bulkGlobal.Take("*", false))
            throw EditorSessions.RateLimited();
    }

    private static EditorError Conflict(string message) => new(409, "conflict", message);

    public object History(Principal principal, Guid? item, long? before)
    {
        var scope = access.For(principal);
        if (item is { } id)
            scope.Item(id);
        var rows = state.History(item, item is null && !principal.Grant.CanReview ? principal.User.Id : null, before)
            .Where(row => Guid.TryParse((string?)row["item_id"], out var target) && scope.Find(target) is not null)
            .Take(item is null ? 50 : 100).Select(ProjectAudit).ToArray();
        return new { history = rows };
    }

    internal static object ProjectAudit(Dictionary<string, object?> row)
    {
        var category = (string)row["category"]!;
        var operation = (string)row["action"]!;
        var detail = StoredObject(row, "detail");
        if (detail is not null)
        {
            detail.Remove("source");
            detail.Remove("url");
            detail.Remove("imageFingerprint");
        }
        return new
        {
            id = row["id"], ts = row["ts"], category, action = operation, outcome = row["outcome"], user = row["username"],
            itemId = row["item_id"], itemName = row["item_name"], itemType = row["item_type"],
            fields = row["fields"] is string list ? JsonNode.Parse(list) : null,
            before = operation is "update" or "revert" ? StoredObject(row, "before") : null,
            after = operation is "update" or "revert" ? StoredObject(row, "after") : null,
            detail, reverts = row["reverts"], reverted = (long)row["reverted"]! != 0, revertible = CanUndo(row),
            requestId = row["change_request_id"], correlationId = row["request_id"]
        };
    }

    public object Requests(Principal principal, string status)
    {
        if (status is not ("pending" or "applied" or "rejected" or "failed" or "conflict"))
            throw EditorError.Invalid("Invalid request status.");
        var scope = access.For(principal);
        var legacyMax = state.LegacyRequestMax();
        var requests = state.Requests(status, principal.Grant.CanReview ? null : principal.User.Id)
            .Where(row => scope.Find(row.ItemId) is not null && CanSeeAffected(scope, row))
            .Take(100).Select(row => new
            {
                id = row.Id, created = row.Created, status = row.Status, requester = row.Requester,
                mine = principal.User.Id == row.RequesterId, itemId = row.ItemId.ToString("N"), itemName = row.ItemName,
                itemType = row.ItemType, operation = row.Operation, summary = row.Summary, reason = row.Reason,
                reviewer = row.Reviewer, reviewed = row.Reviewed, result = row.Result,
                hasAttachment = status == "pending" && row.Blob is not null,
                needsResubmission = status == "pending" && NeedsResubmission(row, legacyMax)
            }).ToArray();
        return new { requests };
    }

    public Picture RequestAttachment(Principal principal, long id)
    {
        var row = state.Request(id);
        var scope = access.For(principal);
        if (row is null || row.Status != "pending" || row.RequesterId != principal.User.Id && !principal.Grant.CanReview
            || scope.Find(row.ItemId) is null || !CanSeeAffected(scope, row))
            throw EditorError.Missing();
        var bytes = state.Blob(row.Blob) ?? throw EditorError.Missing();
        return ProviderOperations.Clean(bytes, null, 320, 10 * 1024 * 1024, local: true);
    }

    private static bool CanSeeAffected(EditorAccess.Scope scope, ChangeRequest row) =>
        row.Payload["affected"] is not JsonArray affected || affected.All(value =>
            Guid.TryParse(Api.String(value), out var id) && scope.Find(id) is not null);
}
