using System.Text.Json.Nodes;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Model.Entities;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;

namespace Jellyfin.Plugin.MetadataEditor;

[ApiController]
[Route("MetadataEditor")]
[Authorize(Policy = EditorAuthentication.SchemeName)]
[EditorResponses]
public sealed class EditorController(IServiceProvider services) : ControllerBase
{
    private EditorAccess Access => Get<EditorAccess>();
    private EditorSessions Sessions => Get<EditorSessions>();
    private EditorState State => Get<EditorState>();
    private MetadataFields Fields => Get<MetadataFields>();
    private EditorCommands Commands => Get<EditorCommands>();
    private ProviderOperations Providers => Get<ProviderOperations>();

    private T Get<T>() where T : notnull => Microsoft.Extensions.DependencyInjection.ServiceProviderServiceExtensions.GetRequiredService<T>(services);

    [AllowAnonymous]
    [HttpGet("")]
    public IActionResult Index()
    {
        if (HttpsRequiredPage() is { } refused)
            return refused;
        if (!Request.Path.Value!.EndsWith('/'))
            return LocalRedirect(Request.PathBase + Request.Path + "/");
        return Asset("index.html", "text/html");
    }

    [AllowAnonymous]
    [HttpGet("app.js")]
    public IActionResult Script() => Asset("app.js", "text/javascript");

    [AllowAnonymous]
    [HttpGet("app.css")]
    public IActionResult Styles() => Asset("app.css", "text/css");

    [AllowAnonymous]
    [HttpGet("icon.svg")]
    public IActionResult Icon() => Asset("icon.svg", "image/svg+xml");

    [AllowAnonymous]
    [HttpGet("Administration")]
    public IActionResult Administration()
    {
        if (HttpsRequiredPage() is { } refused)
            return refused;
        if (!Request.Path.Value!.EndsWith('/'))
            return LocalRedirect(Request.PathBase + Request.Path + "/");
        return Asset("admin.html", "text/html");
    }

    [AllowAnonymous]
    [HttpGet("Administration/admin.js")]
    public IActionResult AdminScript() => Asset("admin.js", "text/javascript");

    [AllowAnonymous]
    [HttpGet("Administration/admin.css")]
    public IActionResult AdminStyles() => Asset("admin.css", "text/css");

    // Browsers navigating here over plain HTTP get a readable explanation and
    // a link to the setup check on the plugin's Jellyfin dashboard page.
    private ContentResult? HttpsRequiredPage()
    {
        if (EditorSessions.SecureTransport(HttpContext))
            return null;
        var setup = System.Net.WebUtility.HtmlEncode(Request.PathBase + "/web/#/configurationpage?name=MetadataEditorSettings");
        var styles = System.Net.WebUtility.HtmlEncode(Request.PathBase + "/MetadataEditor/app.css");
        return new ContentResult
        {
            StatusCode = 403, ContentType = "text/html; charset=utf-8",
            Content = $$"""
                <!doctype html>
                <html lang="en">
                <head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
                <title>Metadata Editor needs HTTPS</title><link rel="stylesheet" href="{{styles}}"></head>
                <body><main class="main"><h1>Metadata Editor needs HTTPS</h1>
                <p>Jellyfin received this request over plain HTTP. Editor sign-in and administration only work when Jellyfin itself sees an HTTPS connection.</p>
                <p>If your browser already shows an <strong>https://</strong> address, a reverse proxy or Tailscale Serve is handling HTTPS and Jellyfin does not trust it yet.</p>
                <p>Sign in to Jellyfin Web as an administrator and open <a href="{{setup}}">Dashboard → Plugins → Metadata Editor</a>. The setup check there detects your situation and can fix the common cases.</p>
                </main></body></html>
                """
        };
    }

    private FileStreamResult Asset(string name, string mime) =>
        File(typeof(Plugin).Assembly.GetManifestResourceStream("Editor." + name)!, mime);

    [AllowAnonymous]
    [HttpGet("healthz")]
    public IActionResult Health([FromQuery] string? deep = null)
    {
        Access.Available();
        if (!State.Ready())
            throw EditorError.Unavailable();
        if (deep is "1" or "true")
        {
            _ = Access.Users().FirstOrDefault();
            return Ok(new { status = "ok", version = Plugin.PluginVersion, jellyfin = true });
        }
        return Ok(new { status = "ok", version = Plugin.PluginVersion });
    }

    [AllowAnonymous]
    [HttpGet("api/session")]
    public async Task<IActionResult> SessionInfo()
    {
        var active = await Sessions.Validate(HttpContext, budget: true);
        return active is { } valid ? Ok(SessionView(valid.Principal, valid.Session)) : Ok(new { authenticated = false, identity = (string?)null });
    }

    [AllowAnonymous]
    [HttpPost("api/login")]
    public async Task<IActionResult> Login()
    {
        EditorSessions.CheckWrite(HttpContext);
        var input = await Api.Object(Request, 4096);
        var active = await Sessions.Login(HttpContext, Api.String(input["username"]), Api.String(input["password"]));
        return Ok(SessionView(active.Principal, active.Session));
    }

    private static object SessionView(Principal current, EditorSession session) => new
    {
        authenticated = true, user = current.User.Username, role = current.Grant.Role, csrf = session.Csrf,
        reviewRequired = current.Grant.ReviewRequired, restrictedLibraries = current.Grant.LibraryIds.Length != 0,
        version = Plugin.PluginVersion
    };

    private async Task<(Principal Principal, EditorSession Session)> Active(bool write = false, bool fresh = false)
    {
        var current = !fresh && HttpContext.Items[EditorAuthentication.Validated] is ValueTuple<Principal, EditorSession> cached
            ? cached : await Sessions.Validate(HttpContext, budget: false) ?? throw EditorError.Unauthorized();
        if (write)
            EditorSessions.CheckWrite(HttpContext, current.Item2);
        return current;
    }

    private async Task<Principal> Live()
    {
        var (principal, session) = await Active(write: true, fresh: true);
        return principal with { AuthenticatedTailnetLogin = session.TailnetLogin };
    }

    [HttpPost("api/logout")]
    public async Task<IActionResult> Logout()
    {
        var current = await Active(write: true);
        await Sessions.Remove(HttpContext, current.Session, "logout");
        return Ok(new { authenticated = false });
    }

    [HttpGet("api/libraries")]
    public async Task<IActionResult> Libraries()
    {
        var scope = Access.For((await Active()).Principal);
        return Ok(new { libraries = scope.Libraries.Select(folder =>
            new { id = folder.Id.ToString("N"), name = folder.Name, type = folder.CollectionType.ToString(), hasImage = folder.HasImage(ImageType.Primary) }).ToArray() });
    }

    [HttpGet("api/items")]
    public async Task<IActionResult> Browse([FromQuery] string? library, [FromQuery] string? search, [FromQuery] string? types,
        [FromQuery] int start = 0, [FromQuery] int limit = 48)
    {
        var principal = (await Active()).Principal;
        if (start is < 0 or > 100000 || limit is < 1 or > 100 || search is { Length: > 100 } || search?.Any(char.IsControl) == true)
            throw EditorError.Invalid("Invalid search or paging.");
        Guid? parent = string.IsNullOrEmpty(library) ? null : ParseId(library);
        if (parent is null && string.IsNullOrWhiteSpace(search) && principal.Grant.LibraryIds.Length > 0)
            throw EditorError.Invalid("Choose a library.");
        var typeNames = types?.Split(',') ?? [];
        var kinds = EditorAccess.MediaKinds.Where(kind => typeNames.Contains(kind.ToString())).ToArray();
        if (kinds.Length == 0)
            kinds = [EditorAccess.MediaKinds[0], EditorAccess.MediaKinds[1]];
        return Ok(Access.For(principal).List(parent, search?.Normalize().Trim(), start, limit, kinds, HttpContext.RequestAborted));
    }

    [HttpGet("api/items/{itemId}")]
    public async Task<IActionResult> Item(string itemId)
    {
        var principal = (await Active()).Principal;
        var scope = Access.For(principal);
        var item = scope.Item(ParseId(itemId));
        var schema = Fields.Schema(item);
        var series = item switch { Episode episode => episode.Series, Season season => season.Series, _ => null };
        var seasonItem = (item as Episode)?.Season;
        var warnings = new List<string>();
        if (item is Folder)
            warnings.Add("Changes to the title, tags or item lock may affect descendants.");
        var writable = principal.Grant.CanEdit && ProviderOperations.WriteRestriction(item) is null;
        var identify = writable && item is MediaBrowser.Controller.Entities.Movies.Movie;
        var refresh = writable && ProviderOperations.Restriction(item, "refresh") is null;
        if (principal.Grant.CanEdit && ProviderOperations.WriteRestriction(item) is { } blocked)
            warnings.Add(blocked);
        else if (principal.Grant.CanEdit && item is Series)
        {
            warnings.Add(ProviderOperations.Restriction(item, "identify")!);
            warnings.Add(ProviderOperations.Restriction(item, "refresh")!);
        }
        var review = EditorCommands.Operations.Where(operation => EditorCommands.Review(principal, operation)).ToArray();
        return Ok(new
        {
            item = new
            {
                id = item.Id.ToString("N"), name = item.Name, type = EditorAccess.Type(item), year = item.ProductionYear,
                seriesName = scope.VisibleId(series) is not null ? series!.Name : null,
                seasonName = scope.VisibleId(seasonItem) is not null ? seasonItem!.Name : null,
                index = item.IndexNumber, parentIndex = item.ParentIndexNumber, seriesId = scope.VisibleId(series), seasonId = scope.VisibleId(seasonItem),
                links = Providers.Links(item).ToArray(), jellyfin = $"{Request.PathBase}/web/#/details?id={item.Id:N}", dateLastSaved = item.DateLastSaved
            },
            fields = schema, order = schema.Keys, values = MetadataFields.Values(item, schema.Keys),
            images = ProviderOperations.ImageTypes.SelectMany(type => item.ImageInfos.Where(info => info.Type == type)
                .Select((info, index) => new { type = type.ToString(), index, width = info.Width, height = info.Height })).ToArray(),
            imageTypes = ProviderOperations.ImageTypes.Select(type => type.ToString()).ToArray(),
            boundedProviderRefresh = true,
            can = new { edit = writable, identify, refresh, bulk = refresh && item is Season, artwork = writable, review = principal.Grant.CanReview },
            reviewRequired = review, warnings
        });
    }

    [HttpGet("api/items/{itemId}/children")]
    public async Task<IActionResult> Children(string itemId) =>
        Ok(Access.For((await Active()).Principal).Children(ParseId(itemId)));

    [HttpGet("api/items/{itemId}/image/{type}")]
    public async Task<IActionResult> Image(string itemId, string type, [FromQuery] int w = 320, [FromQuery] int? index = null)
    {
        var scope = Access.For((await Active()).Principal);
        var id = ParseId(itemId);
        var kind = ProviderOperations.ImageKind(type);
        var i = ProviderOperations.ImageIndex(kind, index) ?? 0;
        BaseItem item = scope.Find(id) ?? (kind == ImageType.Primary ? scope.Library(id) : null) ?? throw EditorError.Missing();
        var bytes = ProviderOperations.ReadLocal(item, kind, i, 20 * 1024 * 1024) ?? throw EditorError.Missing();
        var width = new[] { 160, 320, 480, 720, 1280 }.FirstOrDefault(value => value >= w, 1280);
        var picture = ProviderOperations.Clean(bytes, null, width, 10 * 1024 * 1024, local: true);
        return File(picture.Bytes, picture.Mime);
    }

    [HttpPost("api/items/{itemId}/preview")]
    public async Task<IActionResult> Preview(string itemId)
    {
        await Live();
        var input = await Api.Object(Request);
        return Ok(Commands.Preview(await Live(), ParseId(itemId), input));
    }

    [HttpPost("api/items/{itemId}/update")]
    public Task<IActionResult> Update(string itemId) => Submit(itemId, "update");

    [HttpPost("api/items/{itemId}/refresh")]
    public Task<IActionResult> Refresh(string itemId) => Submit(itemId, "refresh");

    [HttpPost("api/items/{itemId}/identify/search")]
    public Task<IActionResult> SearchProviders(string itemId) => IdentifySearch(itemId, false);

    [HttpPost("api/items/{itemId}/identify/imdb")]
    public Task<IActionResult> SearchImdb(string itemId) => IdentifySearch(itemId, true);

    private async Task<IActionResult> IdentifySearch(string itemId, bool imdbOnly)
    {
        var active = await Active(write: true);
        EditorCommands.RequireEditor(active.Principal);
        var id = ParseId(itemId);
        var input = await Api.Object(Request);
        var item = Access.For(active.Principal).Item(id);
        return Ok(await Providers.IdentifySearch(active.Principal, active.Session, item, input, imdbOnly,
            async () => { var current = await Live(); EditorCommands.RequireEditor(current); ProviderOperations.RequireSupported(Access.For(current).Item(id), "identify"); }, HttpContext.RequestAborted));
    }

    [HttpPost("api/items/{itemId}/identify/apply")]
    public Task<IActionResult> Identify(string itemId) => Submit(itemId, "identify");

    [HttpGet("api/items/{itemId}/remote-images")]
    public async Task<IActionResult> RemoteImages(string itemId, [FromQuery] string type = "Primary", [FromQuery] int start = 0)
    {
        var active = await Active();
        EditorCommands.RequireEditor(active.Principal);
        var id = ParseId(itemId);
        var item = Access.For(active.Principal).Item(id);
        return Ok(await Providers.RemoteImages(active.Principal, active.Session, item, ProviderOperations.ImageKind(type), start,
            async () =>
            {
                var current = (await Active(fresh: true)).Principal;
                EditorCommands.RequireEditor(current);
                Access.For(current).Item(id);
            }, HttpContext.RequestAborted));
    }

    [HttpGet("api/items/{itemId}/candidates/{candidateId}")]
    public async Task<IActionResult> CandidateThumbnail(string itemId, string candidateId)
    {
        var active = await Active();
        EditorCommands.RequireEditor(active.Principal);
        var id = ParseId(itemId);
        Access.For(active.Principal).Item(id);
        var candidate = Providers.Find(active.Session, id, candidateId, "thumbnail");
        var picture = await Providers.Download(Api.String(candidate.Payload["url"]), 320, HttpContext.RequestAborted);
        var current = (await Active(fresh: true)).Principal;
        EditorCommands.RequireEditor(current);
        Access.For(current).Item(id);
        return File(picture.Bytes, picture.Mime);
    }

    [HttpPost("api/items/{itemId}/remote-images/apply")]
    public Task<IActionResult> ApplyRemoteImage(string itemId) => Submit(itemId, "image_remote");

    [HttpPost("api/items/{itemId}/images/{type}")]
    [RequestSizeLimit(50 * 1024 * 1024)]
    public async Task<IActionResult> Upload(string itemId, string type, [FromQuery] int? index = null)
    {
        var principal = await Live();
        EditorCommands.RequireEditor(principal);
        var id = ParseId(itemId);
        ProviderOperations.RequireSupported(Access.For(principal).Item(id), "image_upload");
        ProviderOperations.ImageIndex(ProviderOperations.ImageKind(type), index);
        var mime = Request.ContentType?.Split(';')[0].Trim().ToLowerInvariant();
        if (mime is not ("image/jpeg" or "image/png" or "image/webp"))
            throw new EditorError(415, "unsupported_media_type", "Use JPEG, PNG or WebP.");
        Commands.LimitUpload(principal);
        var limit = EditorAccess.Settings.UploadMaxBytes;
        var bytes = await Api.Body(Request, limit);
        var picture = ProviderOperations.Clean(bytes, mime, null, limit);
        return Result(await Commands.Submit(Live, id, "image_upload", new JsonObject { ["type"] = type, ["index"] = index },
            Correlation(), upload: picture, token: HttpContext.RequestAborted));
    }

    [HttpPost("api/items/{itemId}/images/{type}/delete")]
    public Task<IActionResult> DeleteImage(string itemId, string type) => Submit(itemId, "image_delete", type);

    private async Task<IActionResult> Submit(string itemId, string operation, string? imageType = null)
    {
        var active = await Active(write: true);
        EditorCommands.RequireEditor(active.Principal);
        var id = ParseId(itemId);
        ProviderOperations.RequireSupported(Access.For(active.Principal).Item(id), operation);
        var input = await Api.Object(Request);
        if (imageType is not null)
            input["type"] = imageType;
        var candidate = operation is "identify" or "image_remote"
            ? Providers.Find(active.Session, id, Api.String(input["candidate"]), operation) : null;
        return Result(await Commands.Submit(Live, id, operation, input, Correlation(), candidate, token: HttpContext.RequestAborted));
    }

    [HttpGet("api/items/{itemId}/history")]
    public async Task<IActionResult> ItemHistory(string itemId) =>
        Ok(Commands.History((await Active()).Principal, ParseId(itemId), null));

    [HttpGet("api/history")]
    public async Task<IActionResult> History([FromQuery] long? before = null) =>
        Ok(Commands.History((await Active()).Principal, null, before));

    [HttpPost("api/history/{auditId:long}/revert")]
    public async Task<IActionResult> Revert(long auditId)
    {
        var principal = await Live();
        EditorCommands.RequireEditor(principal);
        var row = State.Entry(auditId);
        if (row is null || !Guid.TryParse((string?)row["item_id"], out var target))
            throw EditorError.Missing();
        Access.For(principal).Item(target);
        var input = await Api.Object(Request);
        input["audit"] = auditId;
        return Result(await Commands.Submit(Live, target, "revert", input, Correlation(), token: HttpContext.RequestAborted));
    }

    [HttpGet("api/requests")]
    public async Task<IActionResult> Requests([FromQuery] string status = "pending") => Ok(Commands.Requests((await Active()).Principal, status));

    [HttpGet("api/requests/{requestId:long}/attachment")]
    public async Task<IActionResult> Attachment(long requestId)
    {
        var picture = Commands.RequestAttachment((await Active(fresh: true)).Principal, requestId);
        return File(picture.Bytes, picture.Mime);
    }

    [HttpPost("api/requests/{requestId:long}/approve")]
    public Task<IActionResult> Approve(long requestId) => Decide(requestId, true);

    [HttpPost("api/requests/{requestId:long}/reject")]
    public Task<IActionResult> Reject(long requestId) => Decide(requestId, false);

    private async Task<IActionResult> Decide(long requestId, bool approve)
    {
        await Live();
        var input = await Api.Object(Request);
        return Result(await Commands.Decide(Live, requestId, approve, Api.Text(input["note"], 500), Correlation(), HttpContext.RequestAborted));
    }

    private static Guid ParseId(string itemId) => Guid.TryParseExact(itemId, "N", out var id) && id != Guid.Empty
        ? id : throw EditorError.Invalid("Invalid item id.");

    private string? Correlation() => EditorSessions.Correlation(HttpContext);
    private IActionResult Result(CommandResult result) => StatusCode(result.HttpStatus, result.Value);
}
