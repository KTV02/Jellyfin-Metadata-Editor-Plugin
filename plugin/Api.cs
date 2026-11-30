using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.Extensions.DependencyInjection;

namespace Jellyfin.Plugin.MetadataEditor;

internal sealed class EditorError(int status, string code, string message, object? extra = null) : Exception(message)
{
    public int Status { get; } = status;
    public string Code { get; } = code;
    public object? Extra { get; } = extra;

    public static EditorError Missing() => new(404, "not_found", "Item not found or not accessible.");
    public static EditorError Invalid(string message) => new(400, "invalid", message);
    public static EditorError Forbidden() => new(403, "forbidden", "Request rejected.");
    public static EditorError Unauthorized() => new(401, "unauthenticated", "Please sign in again.");
    public static EditorError Unavailable() => new(503, "unavailable", "Metadata Editor is unavailable.");
}

internal static class Api
{
    public static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);

    public static JsonNode? Value(object? value) => JsonSerializer.SerializeToNode(value, Json);
    public static string? String(JsonNode? node) => node is JsonValue v && v.TryGetValue<string>(out var s) ? s : null;
    public static bool Bool(JsonNode? node, bool fallback = false) =>
        node is null ? fallback : node is JsonValue v && v.TryGetValue<bool>(out var b) ? b : throw EditorError.Invalid("Expected true or false.");
    public static int? Int(JsonNode? node) => node is null ? null
        : node is JsonValue v && v.TryGetValue<int>(out var n) ? n : throw EditorError.Invalid("Expected a whole number.");

    public static string Text(JsonNode? node, int max)
    {
        var s = node is null ? "" : String(node) ?? throw EditorError.Invalid("Expected text.");
        s = s.Normalize().Trim();
        if (s.Length > max || s.Any(char.IsControl))
            throw EditorError.Invalid("Invalid text.");
        return s;
    }

    public static async Task<byte[]> Body(HttpRequest request, int limit)
    {
        if (request.ContentLength > limit)
            throw new EditorError(413, "too_large", "Request body is too large.");
        using var body = new MemoryStream();
        var buffer = new byte[16384];
        while (true)
        {
            var read = await request.Body.ReadAsync(buffer, request.HttpContext.RequestAborted);
            if (read == 0)
                return body.ToArray();
            if (body.Length + read > limit)
                throw new EditorError(413, "too_large", "Request body is too large.");
            body.Write(buffer, 0, read);
        }
    }

    public static async Task<JsonObject> Object(HttpRequest request, int limit = 65536)
    {
        if (!string.Equals(request.ContentType?.Split(';')[0].Trim(), "application/json", StringComparison.OrdinalIgnoreCase))
            throw new EditorError(415, "unsupported_media_type", "Expected application/json.");
        var bytes = await Body(request, limit);
        try
        {
            using var document = JsonDocument.Parse(bytes, new JsonDocumentOptions { MaxDepth = 16, AllowDuplicateProperties = false });
            return JsonNode.Parse(document.RootElement.GetRawText()) as JsonObject ?? throw EditorError.Invalid("Expected a JSON object.");
        }
        catch (JsonException)
        {
            throw EditorError.Invalid("Invalid JSON.");
        }
    }
}

[AttributeUsage(AttributeTargets.Method)]
internal sealed class EditorPolicyControlAttribute : Attribute;

[AttributeUsage(AttributeTargets.Class)]
internal sealed class EditorResponsesAttribute : Attribute, IAsyncResourceFilter
{
    private static readonly SemaphoreSlim Requests = new(8);

    public async Task OnResourceExecutionAsync(ResourceExecutingContext context, ResourceExecutionDelegate next)
    {
        var http = context.HttpContext;
        var headers = http.Response.Headers;
        headers.CacheControl = "no-store";
        headers["X-Content-Type-Options"] = "nosniff";
        headers["Referrer-Policy"] = "no-referrer";
        headers["X-Frame-Options"] = "DENY";
        headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()";
        headers["Content-Security-Policy"] = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'";
        headers["X-Request-Id"] = Convert.ToHexStringLower(System.Security.Cryptography.RandomNumberGenerator.GetBytes(12));
        var policyControl = context.ActionDescriptor.EndpointMetadata.OfType<EditorPolicyControlAttribute>().Any();
        if (!policyControl && !await Requests.WaitAsync(0, http.RequestAborted))
        {
            AuditDenial(context, 429);
            context.Result = new ObjectResult(new { error = "rate_limited", message = "The editor is busy. Try again shortly." }) { StatusCode = 429 };
            return;
        }
        try
        {
            var executed = await next();
            if (executed.Exception is null || executed.ExceptionHandled || http.Response.HasStarted)
                return;
            if (executed.Exception is OperationCanceledException && http.RequestAborted.IsCancellationRequested)
                return;
            var error = executed.Exception as EditorError ?? EditorError.Unavailable();
            if (error.Status is 401 or 403 or 404 or 429 || error.Code is "unsupported_scope" or "pending_quota")
                AuditDenial(context, error.Status);
            executed.ExceptionHandled = true;
            http.Response.StatusCode = error.Status;
            var payload = Api.Value(error.Extra) as JsonObject ?? new JsonObject();
            payload["error"] = error.Code;
            payload["message"] = error.Message;
            await http.Response.WriteAsJsonAsync(payload);
        }
        finally
        {
            if (!policyControl)
                Requests.Release();
        }
    }
    private static void AuditDenial(ResourceExecutingContext context, int status)
    {
        var http = context.HttpContext;
        if (context.ActionDescriptor is not ControllerActionDescriptor action
            || action.ActionName == nameof(EditorController.Login) && status == 401)
            return;
        Guid? user = http.Items[EditorAuthentication.Validated] is ValueTuple<Principal, EditorSession> active
            ? active.Item1.User.Id : null;
        http.RequestServices.GetRequiredService<EditorState>().Denied(action.ActionName, status, user, EditorSessions.Correlation(http));
    }

}
