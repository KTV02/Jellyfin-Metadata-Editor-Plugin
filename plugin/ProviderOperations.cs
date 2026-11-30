using Jellyfin.Data.Enums;
using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text.Json.Nodes;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Controller.Session;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.Providers;
using SkiaSharp;

namespace Jellyfin.Plugin.MetadataEditor;

internal sealed record Candidate(string Session, Guid Item, string Kind, JsonObject Payload, DateTimeOffset Expires);
internal sealed record Picture(byte[] Bytes, string Mime, string Extension);
internal sealed record ProviderEffect(EditPlan? Edit, bool FoundMetadata);

internal sealed class ProviderOperations(IProviderManager providers, ILibraryManager library, ISessionManager sessions, MetadataFields fields) : IDisposable
{
    internal static readonly ImageType[] ImageTypes = [ImageType.Primary, ImageType.Thumb, ImageType.Logo, ImageType.Banner, ImageType.Art, ImageType.Backdrop];
    private static readonly string[] ProviderKeys = ["Imdb", "Tmdb", "Tvdb"];
    private readonly Dictionary<string, Candidate> _candidates = new(StringComparer.Ordinal);
    private readonly Budget _queries = new(20, TimeSpan.FromMinutes(1));
    private readonly HttpClient _imageClient = new(new SocketsHttpHandler
    {
        AllowAutoRedirect = false,
        UseCookies = false,
        UseProxy = false,
        ConnectCallback = ConnectPublic
    }) { Timeout = TimeSpan.FromSeconds(15) };

    public static ImageType ImageKind(string type) => ImageTypes.FirstOrDefault(value => value.ToString() == type, (ImageType)(-1)) is var found
        && (int)found >= 0 ? found : throw EditorError.Invalid("Unsupported image type.");

    public static int? ImageIndex(ImageType type, int? index)
    {
        if (type != ImageType.Backdrop && index is not (null or 0) || index is < 0 or > 50)
            throw EditorError.Invalid("Invalid image index.");
        return type == ImageType.Backdrop ? index : 0;
    }

    private string Remember(EditorSession session, Guid item, string kind, JsonObject payload)
    {
        lock (_candidates)
        {
            var now = DateTimeOffset.UtcNow;
            foreach (var stale in _candidates.Where(pair => pair.Value.Expires <= now).Select(pair => pair.Key).ToArray())
                _candidates.Remove(stale);
            foreach (var entry in _candidates.Where(pair => pair.Value.Session == session.Key)
                .OrderByDescending(pair => pair.Value.Expires).Skip(99).Select(pair => pair.Key).ToArray())
                _candidates.Remove(entry);
            if (_candidates.Count >= 4096)
                _candidates.Remove(_candidates.MinBy(pair => pair.Value.Expires).Key);
            var id = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(16));
            _candidates.Add(id, new Candidate(session.Key, item, kind, payload, now.AddMinutes(10)));
            return id;
        }
    }

    public Candidate Find(EditorSession session, Guid item, string? id, string? kind = null)
    {
        lock (_candidates)
        {
            if (id is null || id.Length != 32 || !_candidates.TryGetValue(id, out var candidate) || candidate.Item != item
                || candidate.Session != session.Key || candidate.Expires < DateTimeOffset.UtcNow || (kind is not null && candidate.Kind != kind))
                throw EditorError.Invalid("Search again and select a result.");
            return candidate with { Payload = candidate.Payload.DeepClone().AsObject() };
        }
    }

    public async Task<object> IdentifySearch(Principal principal, EditorSession session, BaseItem item, JsonObject input,
        bool imdbOnly, Func<Task> recheck, CancellationToken request)
    {
        RequireSupported(item, "identify");
        Limit(principal);
        var imdb = imdbOnly ? MetadataFields.ProviderId("Imdb", input["imdb"]) ?? throw EditorError.Invalid("Enter an IMDb ID.") : null;
        var name = imdbOnly ? "" : Api.Text(input["name"], 300);
        var year = imdbOnly ? null : Api.Int(input["year"]);
        if (year is < 1800 or > 2200)
            throw EditorError.Invalid("Invalid year.");
        var allowed = providers.GetExternalIdInfos(item).Select(info => info.Key).ToHashSet(StringComparer.OrdinalIgnoreCase);
        var ids = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (imdb is not null)
        {
            if (!allowed.Contains("Imdb"))
                throw EditorError.Invalid("IMDb lookup is unavailable for this item.");
            ids.Add("Imdb", imdb);
        }
        else if (input["providerIds"] is JsonObject submitted)
        {
            foreach (var (key, value) in submitted)
            {
                if (!allowed.Contains(key) || MetadataFields.ProviderId(key, value) is not { } id)
                    throw EditorError.Invalid("Invalid provider ID.");
                ids.Add(key, id);
            }
        }
        else if (input["providerIds"] is not null)
            throw EditorError.Invalid("Invalid provider IDs.");
        if (name.Length == 0 && ids.Count == 0)
            throw EditorError.Invalid("Enter a title or a provider ID.");
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(request);
        timeout.CancelAfter(TimeSpan.FromSeconds(25));
        await recheck();
        var results = await providers.GetRemoteSearchResults<Movie, MovieInfo>(new RemoteSearchQuery<MovieInfo>
            { ItemId = item.Id, SearchInfo = new() { Name = name, Year = year, ProviderIds = ids, IsAutomated = false } }, timeout.Token);

        await recheck();
        var list = new List<object>();
        foreach (var result in results.Take(25))
        {
            var matching = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            var resultIds = result.ProviderIds;
            foreach (var key in ProviderKeys.Where(allowed.Contains))
            {
                var raw = resultIds.FirstOrDefault(pair => pair.Key.Equals(key, StringComparison.OrdinalIgnoreCase)).Value;
                try
                {
                    if (MetadataFields.ProviderId(key, Api.Value(raw)) is { } valid)
                        matching.Add(key, valid);
                }
                catch (EditorError)
                {
                    // A malformed provider value is excluded from the retained candidate.
                }
            }
            if (imdb is not null)
            {
                var reportedImdb = resultIds.FirstOrDefault(pair => pair.Key.Equals("Imdb", StringComparison.OrdinalIgnoreCase)).Value;
                if (reportedImdb is not null && reportedImdb != imdb)
                    continue;
                matching["Imdb"] = imdb;
            }
            if (matching.Count == 0)
                continue;
            var title = Clip(result.Name, 300);
            var provider = Clip(result.SearchProviderName, 60);
            var payload = new JsonObject
            {
                ["name"] = title, ["year"] = result.ProductionYear, ["providerIds"] = Api.Value(matching),
                ["provider"] = provider, ["via"] = imdbOnly ? "imdb" : "search"
            };
            var cid = Remember(session, item.Id, "identify", payload);
            var image = ImageUri(result.ImageUrl);
            if (image is not null)
                image = PreviewLink(item.Id, Remember(session, item.Id, "thumbnail", new JsonObject { ["url"] = image }));
            list.Add(new { id = cid, name = title, year = result.ProductionYear, providerIds = matching, provider,
                date = result.PremiereDate?.ToString("yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture),
                image, overview = Clip(result.Overview, 600) });
        }
        return new { results = list, imdb };
    }

    private static string Clip(string? text, int length) => text is null ? "" : text[..Math.Min(text.Length, length)];

    public async Task<object> RemoteImages(Principal principal, EditorSession session, BaseItem item, ImageType type, int start,
        Func<Task> recheck, CancellationToken request)
    {
        Limit(principal);
        if (start is < 0 or > 400)
            throw EditorError.Invalid("Invalid paging.");
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(request);
        timeout.CancelAfter(TimeSpan.FromSeconds(25));
        await recheck();
        var source = await providers.GetAvailableRemoteImages(item,
            new RemoteImageQuery("") { ImageType = type, IncludeAllLanguages = true }, timeout.Token);
        var available = source.Where(image => image.Type == type && ImageUri(image.Url) is not null).Take(400).ToArray();
        await recheck();
        var results = available.Skip(start).Take(20).Select(image =>
        {
            var payload = new JsonObject { ["url"] = ImageUri(image.Url), ["type"] = type.ToString() };
            var id = Remember(session, item.Id, "image_remote", payload);
            var thumbnail = ImageUri(image.ThumbnailUrl) ?? ImageUri(image.Url);
            return new { id, thumb = PreviewLink(item.Id, Remember(session, item.Id, "thumbnail", new JsonObject { ["url"] = thumbnail })),
                provider = Clip(image.ProviderName, 60), language = Clip(image.Language, 30), width = image.Width, height = image.Height };
        }).ToArray();
        return new { images = results, total = available.Length, start };
    }

    private static string PreviewLink(Guid item, string candidate) => $"api/items/{item:N}/candidates/{candidate}";
    private void Limit(Principal principal)
    {
        if (!_queries.Take(principal.User.Id.ToString("N")))
            throw EditorSessions.RateLimited();
    }

    public static string? ImageUri(string? url)
    {
        if (url is null || url.Length > 2000 || !Uri.TryCreate(url, UriKind.Absolute, out var uri) || uri.Scheme != "https"
            || uri.Port != 443 || uri.UserInfo.Length != 0 || uri.Fragment.Length != 0 || uri.HostNameType != UriHostNameType.Dns
            || !EditorAccess.Settings.RemoteImageHosts.Contains(uri.IdnHost, StringComparer.OrdinalIgnoreCase))
            return null;
        return uri.AbsoluteUri;
    }

    // Resolve at connect time and connect to the vetted address, keeping HTTPS
    // certificate verification against the original hostname.
    private static async ValueTask<Stream> ConnectPublic(SocketsHttpConnectionContext context, CancellationToken token)
    {
        var addresses = await Dns.GetHostAddressesAsync(context.DnsEndPoint.Host, token);
        if (addresses.Length == 0 || addresses.Any(address => !PublicAddress(address)))
            throw EditorError.Invalid("Provider image host is unavailable.");
        foreach (var address in addresses)
        {
            var socket = new Socket(address.AddressFamily, SocketType.Stream, ProtocolType.Tcp);
            try
            {
                await socket.ConnectAsync(new IPEndPoint(address, context.DnsEndPoint.Port), token);
                return new NetworkStream(socket, ownsSocket: true);
            }
            catch (SocketException)
            {
                socket.Dispose();
            }
            catch
            {
                socket.Dispose();
                throw;
            }
        }
        throw EditorError.Unavailable();
    }

    private static bool PublicAddress(IPAddress ip)
    {
        if (ip.IsIPv4MappedToIPv6)
            ip = ip.MapToIPv4();
        var b = ip.GetAddressBytes();
        if (b.Length == 16)
            return (b[0] & 0xe0) == 0x20 && !(b[0] == 0x20 && (b[1] == 0x02 || (b[1] == 0x01 && b[2] < 2)
                || (b[1] == 0x01 && b[2] == 0x0d && b[3] == 0xb8))) && !(b[0] == 0x3f && b[1] == 0xff);
        return b[0] is > 0 and < 224 and not (10 or 127)
            && !(b[0] == 100 && b[1] is >= 64 and <= 127)
            && !(b[0] == 169 && b[1] == 254) && !(b[0] == 172 && b[1] is >= 16 and <= 31)
            && !(b[0] == 192 && (b[1] is 0 or 168 || (b[1] == 88 && b[2] == 99)))
            && !(b[0] == 198 && (b[1] is 18 or 19 || (b[1] == 51 && b[2] == 100)))
            && !(b[0] == 203 && b[1] == 0 && b[2] == 113);
    }

    public async Task<Picture> Download(string? rawUrl, int? width, CancellationToken request)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(request);
        timeout.CancelAfter(TimeSpan.FromSeconds(20));
        var limit = EditorAccess.Settings.UploadMaxBytes;
        for (var redirects = 0; redirects < 4; redirects++)
        {
            var url = ImageUri(rawUrl) ?? throw EditorError.Invalid("Provider image URL is unavailable.");
            using var response = await _imageClient.GetAsync(url, HttpCompletionOption.ResponseHeadersRead, timeout.Token);
            if ((int)response.StatusCode is 301 or 302 or 303 or 307 or 308)
            {
                rawUrl = response.Headers.Location is { } next ? new Uri(new Uri(url), next).AbsoluteUri : null;
                continue;
            }
            if (!response.IsSuccessStatusCode || response.Content.Headers.ContentLength > limit)
                throw EditorError.Invalid("Provider image is unavailable.");
            await using var stream = await response.Content.ReadAsStreamAsync(timeout.Token);
            using var buffer = new MemoryStream();
            var chunk = new byte[16384];
            while (true)
            {
                var size = await stream.ReadAsync(chunk, timeout.Token);
                if (size == 0)
                    break;
                if (buffer.Length + size > limit)
                    throw EditorError.Invalid("Provider image is too large.");
                buffer.Write(chunk, 0, size);
            }
            return Clean(buffer.ToArray(), response.Content.Headers.ContentType?.MediaType, width, limit);
        }
        throw EditorError.Invalid("Too many provider image redirects.");
    }

    private static readonly object DecodeLock = new();

    public static Picture Clean(byte[] bytes, string? declared, int? width, int limit, bool local = false)
    {
        var span = bytes.AsSpan();
        if (!(span.StartsWith(new byte[] { 0xff, 0xd8, 0xff }) || span.StartsWith(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 })
            || (span.Length >= 12 && span.StartsWith("RIFF"u8) && span[8..].StartsWith("WEBP"u8))
            || (local && (span.StartsWith("GIF87a"u8) || span.StartsWith("GIF89a"u8)))))
            throw EditorError.Invalid("Invalid image signature.");
        lock (DecodeLock)
            return Decode(bytes, declared, width, limit, local);
    }

    private static Picture Decode(byte[] bytes, string? declared, int? width, int limit, bool local)
    {
        using var codec = SKCodec.Create(new SKMemoryStream(bytes)) ?? throw EditorError.Invalid("Invalid image.");
        var (mime, ext, format) = codec.EncodedFormat switch
        {
            SKEncodedImageFormat.Jpeg => ("image/jpeg", "jpg", SKEncodedImageFormat.Jpeg),
            SKEncodedImageFormat.Png => ("image/png", "png", SKEncodedImageFormat.Png),
            SKEncodedImageFormat.Webp => ("image/webp", "webp", SKEncodedImageFormat.Webp),
            SKEncodedImageFormat.Gif when local => ("image/png", "png", SKEncodedImageFormat.Png),
            _ => throw EditorError.Invalid("Use JPEG, PNG or WebP.")
        };
        if (declared is not null && !mime.Equals(declared, StringComparison.OrdinalIgnoreCase))
            throw EditorError.Invalid("Image type differs from its declared type.");
        var info = codec.Info;
        var minimum = local || width is not null ? 1 : 64;
        if (info.Width < minimum || info.Height < minimum || info.Width > 10000 || info.Height > 10000
            || (long)info.Width * info.Height > 40_000_000)
            throw EditorError.Invalid("Image dimensions are out of range.");
        using var bitmap = new SKBitmap(info.WithColorType(SKColorType.Rgba8888));
        if (codec.GetPixels(bitmap.Info, bitmap.GetPixels()) != SKCodecResult.Success)
            throw EditorError.Invalid("Incomplete image.");
        var scaledWidth = Math.Min(info.Width, width ?? info.Width);
        using var scaled = scaledWidth == info.Width ? null : bitmap.Resize(
            new SKImageInfo(scaledWidth, Math.Max(1, info.Height * scaledWidth / info.Width)), new SKSamplingOptions(SKFilterMode.Linear));
        if (scaledWidth != info.Width && scaled is null)
            throw EditorError.Invalid("Image resize failed.");
        using var image = SKImage.FromBitmap(scaled ?? bitmap);
        using var encoded = image.Encode(format, format == SKEncodedImageFormat.Webp ? 100 : 92);
        if (encoded is null || encoded.Size > limit)
            throw EditorError.Invalid("Processed image is too large.");
        return new Picture(encoded.ToArray(), mime, ext);
    }

    public static byte[]? ReadLocal(BaseItem item, ImageType type, int index, int limit)
    {
        var image = item.GetImageInfo(type, index);
        if (image is null || !image.IsLocalFile || !Path.IsPathFullyQualified(image.Path))
            return null;
        var file = new FileInfo(image.Path);
        if (!file.Exists || file.Length > limit)
            return null;
        using var stream = file.OpenRead();
        if (stream.Length > limit)
            return null;
        var data = new byte[stream.Length];
        stream.ReadExactly(data);
        return data;
    }

    public async Task Save(BaseItem item, Picture picture, ImageType type, int? index, CancellationToken token)
    {
        using var stream = new MemoryStream(picture.Bytes, writable: false);
        await providers.SaveImage(item, stream, picture.Mime, type, index, token);
        await item.UpdateToRepositoryAsync(ItemUpdateType.ImageUpdate, token);
    }

    public bool Transcoding() => sessions.Sessions.Any(session => session.NowPlayingItem is not null
        && session.LastPlaybackCheckIn >= DateTime.UtcNow.AddSeconds(-120) && session.PlayState?.IsPaused != true
        && (session.TranscodingInfo is { } transcode ? !transcode.IsVideoDirect || !transcode.IsAudioDirect
            : session.PlayState?.PlayMethod != MediaBrowser.Model.Session.PlayMethod.DirectPlay));

    // The host can create and update other video records during a repository save.
    internal static string? WriteRestriction(BaseItem item) => item is Video video
        && (video.LocalAlternateVersions.Length != 0 || video.HasLocalAlternateVersions
            || video.LinkedAlternateVersions.Length != 0 || video.PrimaryVersionId.HasValue || video.OwnerId != Guid.Empty)
        ? "This video is owned by another item or has alternate versions. Use Jellyfin administration to change it."
        : null;

    internal static string? Restriction(BaseItem item, string operation) => WriteRestriction(item) ?? operation switch
    {
        "identify" when item is not Movie =>
            "Identification is available for single-version movies. Use Jellyfin administration to identify a series.",
        "refresh" when item is not (Movie or Episode or Season) =>
            "Refreshing a series can create or change child records. Use Jellyfin administration for the full series, or refresh a season or episode here.",
        _ => null
    };

    internal static void RequireSupported(BaseItem item, string operation)
    {
        if (Restriction(item, operation) is { } reason)
            throw new EditorError(409, "unsupported_scope", reason);
    }

    public async Task<ProviderEffect> Refresh(BaseItem item, bool full, bool replaceImages, RemoteSearchResult? identify,
        Func<Task<BaseItem>> live, CancellationToken token)
    {
        RequireSupported(item, "refresh");
        if (item.IsLocked)
            return new(null, false);
        // Native metadata services can write shared people and library records.
        var source = item switch
        {
            Movie movie => await Fetch<Movie, MovieInfo>(movie, identify, live, token),
            Episode episode => await Fetch<Episode, EpisodeInfo>(episode, null, live, token),
            Season season => await Fetch<Season, SeasonInfo>(season, null, live, token),
            _ => null
        };

        item = await live();
        if (item.IsLocked)
            return new(null, false);
        EditPlan? edit = null;
        if (source is not null || identify is not null)
        {
            var plan = fields.PlanProviderValues(item, source, identify?.ProviderIds, full);
            if (plan.After.Count != 0)
            {
                await MetadataFields.ApplyItem(item, plan, token);
                edit = plan;
            }
        }

        item = await live();
        if (!item.IsLocked && (replaceImages || !item.HasImage(ImageType.Primary)))
        {
            var images = await providers.GetAvailableRemoteImages(item,
                new RemoteImageQuery("") { ImageType = ImageType.Primary }, token);
            var selected = images.Where(image => image.Type == ImageType.Primary)
                .Select(image => ImageUri(image.Url)).FirstOrDefault(url => url is not null);
            if (selected is not null)
            {
                await live();
                var picture = await Download(selected, null, token);
                item = await live();
                if (!item.IsLocked && (replaceImages || !item.HasImage(ImageType.Primary)))
                    await Save(item, picture, ImageType.Primary, 0, token);
            }
        }
        token.ThrowIfCancellationRequested();
        return new(edit, source is not null);
    }

    private async Task<BaseItem?> Fetch<T, TLookup>(T item, RemoteSearchResult? identify, Func<Task<BaseItem>> live, CancellationToken token)
        where T : BaseItem, IHasLookupInfo<TLookup>
        where TLookup : ItemLookupInfo, new()
    {
        var enabled = providers.GetMetadataProviders<T>(item, library.GetLibraryOptions(item))
            .OfType<IRemoteMetadataProvider<T, TLookup>>();
        foreach (var provider in enabled.OrderByDescending(provider => identify is not null
            && provider.Name.Equals(identify.SearchProviderName, StringComparison.OrdinalIgnoreCase)).Take(8))
        {
            var current = (T)await live();
            if (current.IsLocked)
                return null;
            var lookup = current.GetLookupInfo();
            lookup.ProviderIds = new(identify?.ProviderIds ?? lookup.ProviderIds, StringComparer.OrdinalIgnoreCase);
            if (lookup is EpisodeInfo episode)
            {
                episode.SeriesProviderIds = new(episode.SeriesProviderIds, StringComparer.OrdinalIgnoreCase);
                episode.SeasonProviderIds = new(episode.SeasonProviderIds, StringComparer.OrdinalIgnoreCase);
            }
            else if (lookup is SeasonInfo season)
                season.SeriesProviderIds = new(season.SeriesProviderIds, StringComparer.OrdinalIgnoreCase);
            if (identify is not null)
            {
                lookup.Name = identify.Name;
                lookup.Year = identify.ProductionYear;
            }
            lookup.IsAutomated = false;
            token.ThrowIfCancellationRequested();
            var found = await provider.GetMetadata(lookup, token);
            token.ThrowIfCancellationRequested();
            if (found.HasMetadata && found.Item is not null)
                return found.Item;
        }
        return null;
    }

    public IEnumerable<object> Links(BaseItem item) => providers.GetExternalUrls(item)
        .Where(link => link.Url is { Length: < 500 } && Uri.TryCreate(link.Url, UriKind.Absolute, out var uri)
            && uri.Scheme == "https" && uri.Host.Length != 0 && uri.UserInfo.Length == 0)
        .Take(8).Select(link => new { name = Clip(link.Name, 40), url = link.Url });

    public void Dispose() => _imageClient.Dispose();
}
