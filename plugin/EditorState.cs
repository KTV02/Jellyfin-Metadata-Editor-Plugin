using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using MediaBrowser.Common.Configuration;
using Microsoft.Data.Sqlite;

namespace Jellyfin.Plugin.MetadataEditor;

internal sealed record Grant(Guid UserId, string Name, string Role, bool ReviewRequired, Guid[] LibraryIds, string[] TailnetLogins, string Note)
{
    public bool CanEdit => Role is "editor" or "reviewer";
    public bool CanReview => Role == "reviewer";
}

internal sealed record ChangeRequest(long Id, string Created, string Status, Guid RequesterId, string Requester,
    Guid ItemId, string ItemName, string ItemType, string Operation, JsonObject Payload, JsonArray Summary,
    string Reason, string? Reviewer, string? Reviewed, string? Result, string? Blob);

internal sealed class EditorState : IDisposable
{
    private const string ZeroHash = "0000000000000000000000000000000000000000000000000000000000000000";
    private const string AuditColumns = "ts,category,action,outcome,user_id,username,tailscale_login,item_id,item_name,item_type,fields,before,after,detail,request_id,change_request_id,reverts,artwork_blob";
    private static readonly string[] Columns = AuditColumns.Split(',');
    private readonly string _database;
    private readonly string _blobs;
    private readonly object _setup = new();
    private readonly object _operationLock = new();
    private Operation? _operation;
    private readonly Budget _denials = new(120, TimeSpan.FromHours(1));
    private bool _initialized;

    public EditorState(IApplicationPaths paths)
    {
        Root = Path.Combine(paths.ProgramDataPath, "metadata-editor");
        _database = Path.Combine(Root, "editor.sqlite3");
        _blobs = Path.Combine(Root, "artwork-history");
    }

    public string Root { get; }
    public SemaphoreSlim Mutation { get; } = new(1);

    public sealed class Operation(EditorState owner, Guid actor, Guid requester, CancellationToken request) : IDisposable
    {
        private readonly CancellationTokenSource _stop = CancellationTokenSource.CreateLinkedTokenSource(request);

        public CancellationToken Token => _stop.Token;
        public void Invalidate(Guid? user)
        {
            if (user is null || user == actor || user == requester)
                _ = _stop.CancelAsync();
        }

        public void Dispose()
        {
            lock (owner._operationLock)
                owner._operation = null;
            _stop.Dispose();
        }
    }

    public Operation ActiveOperation(Guid actor, Guid requester, CancellationToken request)
    {
        lock (_operationLock)
            return _operation = new(this, actor, requester, request);
    }

    public void InvalidateOperation(Guid? user = null)
    {
        lock (_operationLock)
            _operation?.Invalidate(user);
    }

    public void Denied(string action, int status, Guid? actor, string? correlation)
    {
        if (!_denials.Take("*"))
            return;
        try
        {
            Event("security", action, "denied", actor, null, correlation, Api.Value(new { status }));
        }
        catch (Exception error) when (error is SqliteException or IOException or UnauthorizedAccessException or EditorError)
        {
            // A failing audit store must never turn a denial into permission.
        }
    }

    private SqliteConnection Connect()
    {
        if (!OperatingSystem.IsLinux())
            throw EditorError.Unavailable();
        lock (_setup)
        {
            if (!_initialized)
            {
                Directory.CreateDirectory(Root, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
                Directory.CreateDirectory(_blobs, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
                File.SetUnixFileMode(Root, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
                File.SetUnixFileMode(_blobs, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
                using var initial = Open();
                File.SetUnixFileMode(_database, UnixFileMode.UserRead | UnixFileMode.UserWrite);
                using var transaction = initial.BeginTransaction();
                var version = Convert.ToInt32(Scalar(initial, transaction, "PRAGMA user_version"), CultureInfo.InvariantCulture);
                if (version == 0)
                {
                    using var schema = typeof(Plugin).Assembly.GetManifestResourceStream("Editor.schema.sql")!;
                    using var reader = new StreamReader(schema);
                    Execute(initial, transaction, reader.ReadToEnd());
                    Execute(initial, transaction, """
                        CREATE TABLE IF NOT EXISTS editor_intents(
                          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, item_id TEXT NOT NULL,
                          operation TEXT NOT NULL, actor_id TEXT NOT NULL, actor_name TEXT NOT NULL,
                          request INTEGER, status TEXT NOT NULL, command TEXT NOT NULL);
                        CREATE UNIQUE INDEX IF NOT EXISTS editor_claim ON editor_intents(request) WHERE request IS NOT NULL AND status='running';
                        PRAGMA user_version=1;
                        """);
                }
                else if (version is not (1 or 2))
                    throw EditorError.Unavailable();

                Execute(initial, transaction, "CREATE TABLE IF NOT EXISTS editor_disabled_grants(user_id TEXT PRIMARY KEY)");
                if (version < 2)
                {
                    Execute(initial, transaction, """
                        ALTER TABLE editor_intents ADD COLUMN started_items INTEGER NOT NULL DEFAULT 0;
                        ALTER TABLE editor_intents ADD COLUMN completed_items INTEGER NOT NULL DEFAULT 0;
                        ALTER TABLE editor_intents ADD COLUMN backup TEXT;
                        INSERT OR IGNORE INTO editor_disabled_grants SELECT user_id FROM grants
                          WHERE EXISTS(SELECT 1 FROM meta WHERE key='editor_import_fingerprint')
                            AND NOT EXISTS(SELECT 1 FROM meta WHERE key='editor_legacy_request_max');
                        INSERT OR IGNORE INTO meta(key,value)
                          SELECT 'editor_legacy_request_max',COALESCE((SELECT MAX(id) FROM change_requests),0)
                          WHERE EXISTS(SELECT 1 FROM meta WHERE key='editor_import_fingerprint');
                        PRAGMA user_version=2;
                        """);
                }
                var interrupted = Read(initial, transaction, "SELECT * FROM editor_intents WHERE status='running' ORDER BY id");
                foreach (var intent in interrupted)
                {
                    if (intent["request"] is long request)
                        Execute(initial, transaction, "UPDATE change_requests SET status='failed',blob=NULL,result='Interrupted execution. Inspect the item before resubmitting.' WHERE id=$p0", request);
                    Audit(initial, transaction, "change", (string)intent["operation"]!, "interrupted",
                        Guid.Parse((string)intent["actor_id"]!), (string)intent["actor_name"]!, Guid.Parse((string)intent["item_id"]!),
                        detail: Api.Value(new { startedItems = intent["started_items"], completedItems = intent["completed_items"] }),
                        request: intent["request"] as long?, blob: intent["backup"] as string);
                }
                Execute(initial, transaction, "UPDATE editor_intents SET status='interrupted' WHERE status='running'");
                transaction.Commit();
                _initialized = true;
            }
        }
        return Open();
    }

    private SqliteConnection Open()
    {
        var db = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = _database, Pooling = false, DefaultTimeout = 5
        }.ToString());
        db.Open();
        return db;
    }

    private static SqliteCommand Command(SqliteConnection db, SqliteTransaction? transaction, string sql, params object?[] values)
    {
        var cmd = db.CreateCommand();
        cmd.Transaction = transaction;
        cmd.CommandText = sql;
        for (var i = 0; i < values.Length; i++)
            cmd.Parameters.AddWithValue("$p" + i, values[i] ?? DBNull.Value);
        return cmd;
    }

    private static int Execute(SqliteConnection db, SqliteTransaction? tx, string sql, params object?[] values)
    {
        using var cmd = Command(db, tx, sql, values);
        return cmd.ExecuteNonQuery();
    }

    private static object? Scalar(SqliteConnection db, SqliteTransaction? tx, string sql, params object?[] values)
    {
        using var cmd = Command(db, tx, sql, values);
        return cmd.ExecuteScalar();
    }

    private static List<Dictionary<string, object?>> Read(SqliteConnection db, SqliteTransaction? tx, string sql, params object?[] values) =>
        StreamRows(db, tx, sql, values).ToList();

    private static IEnumerable<Dictionary<string, object?>> StreamRows(SqliteConnection db, SqliteTransaction? tx, string sql, params object?[] values)
    {
        using var cmd = Command(db, tx, sql, values);
        using var records = cmd.ExecuteReader();
        while (records.Read())
        {
            var row = new Dictionary<string, object?>();
            for (var i = 0; i < records.FieldCount; i++)
                row.Add(records.GetName(i), records.IsDBNull(i) ? null : records.GetValue(i));
            yield return row;
        }
    }

    private static string Now() => DateTimeOffset.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:sszzz", CultureInfo.InvariantCulture);
    private static string Id(Guid id) => id.ToString("N");
    private static string? Id(Guid? id) => id?.ToString("N");
    private static long LastId(SqliteConnection db, SqliteTransaction tx) => (long)Scalar(db, tx, "SELECT last_insert_rowid()")!;

    public bool Ready()
    {
        using var db = Connect();
        return Scalar(db, null, "SELECT 1") is 1L;
    }

    public Grant? Grant(Guid user)
    {
        using var db = Connect();
        return Read(db, null, "SELECT * FROM grants WHERE user_id=$p0 AND NOT EXISTS(SELECT 1 FROM editor_disabled_grants WHERE user_id=$p0)", Id(user)).Select(ParseGrant).SingleOrDefault();
    }

    public Grant[] Grants()
    {
        using var db = Connect();
        return Read(db, null, "SELECT * FROM grants ORDER BY username").Select(ParseGrant).ToArray();
    }

    private static Grant ParseGrant(Dictionary<string, object?> row) => new(
        Guid.Parse((string)row["user_id"]!), (string)row["username"]!, (string)row["role"]!,
        (long)row["review_required"]! != 0,
        JsonSerializer.Deserialize<string[]>((string)row["library_ids"]!)!.Select(Guid.Parse).ToArray(),
        JsonSerializer.Deserialize<string[]>((string)row["tailscale_logins"]!)!, (string)row["note"]!);

    public bool GrantWithheld(Guid user)
    {
        using var db = Connect();
        return Scalar(db, null, "SELECT 1 FROM editor_disabled_grants WHERE user_id=$p0", Id(user)) is 1L;
    }

    public void SaveGrant(Grant? grant, Guid user, Guid admin, string name, string? correlation)
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        Execute(db, tx, "DELETE FROM editor_disabled_grants WHERE user_id=$p0", Id(user));
        if (grant is null)
        {
            Execute(db, tx, "DELETE FROM grants WHERE user_id=$p0", Id(user));
            Execute(db, tx, """
                UPDATE change_requests SET status='failed',blob=NULL,result='The requester grant was revoked.'
                WHERE requester_id=$p0 AND status='pending'
                AND NOT EXISTS(SELECT 1 FROM editor_intents WHERE request=change_requests.id AND status='running')
                """, Id(user));
        }
        else
            Execute(db, tx, """
                INSERT INTO grants(user_id,username,role,review_required,library_ids,tailscale_logins,granted_at,granted_by,note)
                VALUES($p0,$p1,$p2,$p3,$p4,$p5,$p6,$p7,$p8)
                ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,role=excluded.role,review_required=excluded.review_required,
                library_ids=excluded.library_ids,tailscale_logins=excluded.tailscale_logins,granted_at=excluded.granted_at,
                granted_by=excluded.granted_by,note=excluded.note
                """, Id(user), grant.Name, grant.Role, grant.ReviewRequired, JsonSerializer.Serialize(grant.LibraryIds.Select(Id)),
                JsonSerializer.Serialize(grant.TailnetLogins), Now(), Id(admin), grant.Note);
        Audit(db, tx, "admin", grant is null ? "revoke_grant" : "save_grant", "applied", admin, name,
            detail: Api.Value(new { target = Id(user), role = grant?.Role }), correlation: correlation);
        tx.Commit();
    }

    public void Event(string category, string action, string outcome, Guid? actor, string? name, string? correlation, JsonNode? detail = null)
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        Audit(db, tx, category, action, outcome, actor, name, detail: detail, correlation: correlation);
        tx.Commit();
    }

    private static long Audit(SqliteConnection db, SqliteTransaction tx, string category, string action, string outcome,
        Guid? actor, string? name, Guid? item = null, string? itemName = null, string? itemType = null, JsonObject? before = null,
        JsonObject? after = null, JsonNode? detail = null, string? correlation = null, long? request = null, long? reverts = null, string? blob = null)
    {
        var prev = (string?)Scalar(db, tx, "SELECT chain FROM audit ORDER BY id DESC LIMIT 1")
            ?? Anchor(db, tx);
        object?[] record = [Now(), category, action, outcome, Id(actor), name, null, Id(item), itemName, itemType,
            before is null ? null : JsonSerializer.Serialize(before.Select(pair => pair.Key)), before?.ToJsonString(), after?.ToJsonString(),
            detail?.ToJsonString(), correlation, request, reverts, blob];
        var args = string.Join(',', Enumerable.Range(0, record.Length + 1).Select(i => "$p" + i));
        Execute(db, tx, $"INSERT INTO audit({AuditColumns},chain) VALUES({args})", [.. record, Chain(prev, record)]);
        return LastId(db, tx);
    }

    // Standalone hashes the outer array using Python's ensure_ascii=False representation.
    // Nested JSON columns remain their original stored strings, including whitespace.
    private static string Chain(string previous, IEnumerable<object?> values)
    {
        var canonical = "[" + string.Join(", ", values.Select(value => value switch
        {
            null => "null",
            string s => PythonString(s),
            long n => n.ToString(CultureInfo.InvariantCulture),
            _ => throw new InvalidDataException("Unexpected audit column type.")
        })) + "]";
        return Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(previous + canonical)));
    }

    private static string PythonString(string value)
    {
        var text = new StringBuilder().Append('"');
        foreach (var c in value)
        {
            text.Append(c switch
            {
                '"' => "\\\"", '\\' => "\\\\", '\b' => "\\b", '\f' => "\\f",
                '\n' => "\\n", '\r' => "\\r", '\t' => "\\t",
                < ' ' => "\\u" + ((int)c).ToString("x4", CultureInfo.InvariantCulture),
                _ => c.ToString()
            });
        }
        return text.Append('"').ToString();
    }

    private static string Anchor(SqliteConnection db, SqliteTransaction? tx) =>
        (string?)Scalar(db, tx, "SELECT value FROM meta WHERE key='chain_anchor'") ?? ZeroHash;

    public object Verify()
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        var rows = Read(db, tx, "SELECT * FROM audit ORDER BY id");
        var previous = Anchor(db, tx);
        long count = 0;
        foreach (var row in rows)
        {
            previous = Chain(previous, Columns.Select(column => row[column]));
            if (previous != (string)row["chain"]!)
                return new { valid = false, at = row["id"], count };
            count++;
        }
        return new { valid = true, count };
    }

    public long Queue(Principal principal, ItemKey item, CommandData command, JsonArray summary, Picture? upload, string? correlation)
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        var settings = EditorAccess.Settings;
        if (!settings.Enabled || Scalar(db, tx, """
            SELECT 1 FROM grants WHERE user_id=$p0 AND role IN ('editor','reviewer')
            AND NOT EXISTS(SELECT 1 FROM editor_disabled_grants WHERE user_id=$p0)
            """, Id(principal.User.Id)) is not 1L)
            throw EditorError.Forbidden();
        var globalCount = (long)Scalar(db, tx, "SELECT COUNT(*) FROM change_requests WHERE status='pending'")!;
        var userCount = (long)Scalar(db, tx, "SELECT COUNT(*) FROM change_requests WHERE status='pending' AND requester_id=$p0",
            Id(principal.User.Id))!;
        if (globalCount >= settings.PendingMaxRequests || userCount >= 50)
            throw new EditorError(409, "pending_quota", "The pending review limit has been reached. Withdraw a request or ask a reviewer to decide it.");
        if (upload is not null)
        {
            var used = Read(db, tx, "SELECT DISTINCT blob FROM change_requests WHERE status='pending' AND blob IS NOT NULL")
                .Sum(row => BlobFile((string)row["blob"]!)?.Length ?? 0L);
            if (upload.Bytes.LongLength > settings.PendingArtworkMaxBytes - used)
                throw new EditorError(409, "pending_quota", "The pending artwork limit has been reached. Withdraw an upload or ask a reviewer to decide it.");
            command = command with { Blob = SaveBlob(upload.Bytes, upload.Extension) };
        }
        try
        {
            Execute(db, tx, """
                INSERT INTO change_requests(created_at,status,requester_id,requester_name,item_id,item_name,item_type,operation,payload,summary,reason,blob)
                VALUES($p0,'pending',$p1,$p2,$p3,$p4,$p5,$p6,$p7,$p8,$p9,$p10)
                """, Now(), Id(principal.User.Id), principal.User.Username, Id(item.Id), item.Name, item.Type,
                command.Operation, command.Payload.ToJsonString(), summary.ToJsonString(), command.Reason, command.Blob);
            var id = LastId(db, tx);
            Audit(db, tx, "change", command.Operation, "pending_review", principal.User.Id, principal.User.Username,
                item.Id, item.Name, item.Type, correlation: correlation, request: id);
            tx.Commit();
            return id;
        }
        catch
        {
            BlobFile(command.Blob)?.Delete();
            throw;
        }
    }

    public ChangeRequest? Request(long id)
    {
        using var db = Connect();
        return Read(db, null, "SELECT * FROM change_requests WHERE id=$p0", id).Select(ParseRequest).SingleOrDefault();
    }

    public long LegacyRequestMax()
    {
        using var db = Connect();
        return long.TryParse((string?)Scalar(db, null, "SELECT value FROM meta WHERE key='editor_legacy_request_max'"),
            CultureInfo.InvariantCulture, out var id) ? id : 0;
    }

    public IEnumerable<ChangeRequest> Requests(string status, Guid? user)
    {
        using var db = Connect();
        foreach (var row in StreamRows(db, null,
            "SELECT * FROM change_requests WHERE status=$p0 AND ($p1 IS NULL OR requester_id=$p1) ORDER BY id DESC", status, Id(user)))
            yield return ParseRequest(row);
    }

    private static ChangeRequest ParseRequest(Dictionary<string, object?> row) => new(
        (long)row["id"]!, (string)row["created_at"]!, (string)row["status"]!, Guid.Parse((string)row["requester_id"]!),
        (string)row["requester_name"]!, Guid.Parse((string)row["item_id"]!), (string)row["item_name"]!, (string)row["item_type"]!,
        (string)row["operation"]!, JsonNode.Parse((string)row["payload"]!)!.AsObject(), JsonNode.Parse((string)row["summary"]!)!.AsArray(),
        (string)row["reason"]!, (string?)row["reviewer_name"], (string?)row["reviewed_at"], (string?)row["result"], (string?)row["blob"]);

    public void CloseRequest(ChangeRequest request, Principal reviewer, string outcome, string note, string? correlation)
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        if (Execute(db, tx, """
            UPDATE change_requests SET status=$p0,blob=NULL,reviewer_id=$p1,reviewer_name=$p2,reviewed_at=$p3,result=$p4
            WHERE id=$p5 AND status='pending' AND NOT EXISTS(
              SELECT 1 FROM editor_intents WHERE request=$p5 AND status='running')
            """, outcome, Id(reviewer.User.Id), reviewer.User.Username, Now(), note, request.Id) != 1)
            throw new EditorError(409, "conflict", "Request already decided.");
        Audit(db, tx, "change", request.Operation, outcome, request.RequesterId, request.Requester,
            request.ItemId, request.ItemName, request.ItemType,
            detail: Api.Value(new { reviewer = reviewer.User.Username, note }), correlation: correlation, request: request.Id);
        tx.Commit();
    }

    public long Start(Principal actor, ItemKey item, CommandData command, ChangeRequest? request, Principal? reviewer, string? backup)
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        if (request is not null && Execute(db, tx, """
            UPDATE change_requests SET reviewer_id=$p0,reviewer_name=$p1,reviewed_at=$p2
            WHERE id=$p3 AND status='pending' AND NOT EXISTS(
              SELECT 1 FROM editor_intents WHERE request=$p3 AND status='running')
            """, Id(reviewer!.User.Id), reviewer.User.Username, Now(), request.Id) != 1)
            throw new EditorError(409, "conflict", "Request already decided.");
        Execute(db, tx, """
            INSERT INTO editor_intents(ts,item_id,operation,actor_id,actor_name,request,status,command,backup)
            VALUES($p0,$p1,$p2,$p3,$p4,$p5,'running',$p6,$p7)
            """, Now(), Id(item.Id), command.Operation, Id(actor.User.Id), actor.User.Username, request?.Id, command.Payload.ToJsonString(), backup);
        var id = LastId(db, tx);
        tx.Commit();
        return id;
    }

    public void Progress(long intent, int started, int completed)
    {
        using var db = Connect();
        Execute(db, null, "UPDATE editor_intents SET started_items=$p0,completed_items=$p1 WHERE id=$p2 AND status='running'",
            started, completed, intent);
    }

    public long Finish(long intent, Principal actor, ItemKey item, CommandData command, Effect effect, ChangeRequest? request,
        Principal? reviewer, string? correlation)
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        Execute(db, tx, "UPDATE editor_intents SET status=$p0 WHERE id=$p1 AND status='running'", effect.Status, intent);
        if (request is not null)
            Execute(db, tx, "UPDATE change_requests SET status=$p0,blob=NULL,result=$p1 WHERE id=$p2",
                effect.Status is "applied" or "applied_with_differences" or "queued" ? "applied" : "failed", effect.Status, request.Id);
        var detail = effect.Detail ?? new JsonObject();
        detail["reason"] = command.Reason;
        detail["reviewer"] = reviewer?.User.Username;
        var id = Audit(db, tx, "change", command.Operation, effect.Status, actor.User.Id, actor.User.Username, item.Id, item.Name,
            item.Type, effect.Before, effect.After, detail, correlation, request?.Id, effect.Reverts, effect.Blob);
        tx.Commit();
        return id;
    }

    public IEnumerable<Dictionary<string, object?>> History(Guid? item, Guid? actor, long? before, string category = "change")
    {
        using var db = Connect();
        foreach (var row in StreamRows(db, null, """
            SELECT a.*,EXISTS(SELECT 1 FROM audit b WHERE b.reverts=a.id AND b.outcome IN ('applied','applied_with_differences')) AS reverted
            FROM audit a WHERE a.category=$p0 AND ($p1 IS NULL OR a.item_id=$p1)
            AND ($p2 IS NULL OR a.user_id=$p2) AND ($p3 IS NULL OR a.id<$p3) ORDER BY a.id DESC
            """, category, Id(item), Id(actor), before))
            yield return row;
    }

    public Dictionary<string, object?>? Entry(long id)
    {
        using var db = Connect();
        return Read(db, null, """
            SELECT a.*,EXISTS(SELECT 1 FROM audit b WHERE b.reverts=a.id AND b.outcome IN ('applied','applied_with_differences')) AS reverted
            FROM audit a WHERE a.id=$p0 AND a.category='change'
            """, id).SingleOrDefault();
    }

    public string SaveBlob(byte[] bytes, string ext)
    {
        if (!OperatingSystem.IsLinux())
            throw EditorError.Unavailable();
        var hash = Convert.ToHexStringLower(SHA256.HashData(bytes));
        var name = DateTimeOffset.UtcNow.ToUnixTimeSeconds() + "-" + Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(8)) + "-" + hash + "." + ext;
        var path = Path.Combine(_blobs, name);
        using var file = new FileStream(path, new FileStreamOptions
        {
            Mode = FileMode.CreateNew, Access = FileAccess.Write, UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite
        });
        file.Write(bytes);
        file.Flush(true);
        return name;
    }

    private FileInfo? BlobFile(string? name)
    {
        if (name is null || name.Length is < 10 or > 150 || name != Path.GetFileName(name)
            || name.Any(c => !char.IsAsciiLetterOrDigit(c) && c is not '-' and not '_' and not '.'))
            return null;
        var file = new FileInfo(Path.Combine(_blobs, name));
        return file.Exists && file.LinkTarget is null ? file : null;
    }

    public byte[]? Blob(string? name, int maxBytes = 50 * 1024 * 1024)
    {
        if (BlobFile(name) is not { } file || file.Length > maxBytes)
            return null;
        var bytes = File.ReadAllBytes(file.FullName);
        var last = Path.GetFileNameWithoutExtension(file.Name).Split('-')[^1];
        if (last.Length == 64 && !last.Equals(Convert.ToHexStringLower(SHA256.HashData(bytes)), StringComparison.Ordinal))
            return null;
        return bytes;
    }

    public int Purge(Settings settings)
    {
        using var db = Connect();
        using var tx = db.BeginTransaction();
        var change = DateTimeOffset.UtcNow.AddDays(-settings.AuditRetentionDays);
        var security = DateTimeOffset.UtcNow.AddDays(-settings.SecurityRetentionDays);
        var rows = Read(db, tx, "SELECT id,ts,category,chain FROM audit ORDER BY id");
        var last = rows.TakeWhile(row =>
            DateTimeOffset.Parse((string)row["ts"]!, CultureInfo.InvariantCulture) <
            ((string)row["category"]! == "security" ? security : change)).LastOrDefault();
        var count = 0;
        if (last is not null)
        {
            Execute(db, tx, "INSERT INTO meta(key,value) VALUES('chain_anchor',$p0) ON CONFLICT(key) DO UPDATE SET value=excluded.value", last["chain"]);
            count = Execute(db, tx, "DELETE FROM audit WHERE id<=$p0", last["id"]);
        }
        var pendingCutoff = DateTimeOffset.UtcNow.AddDays(-settings.PendingRetentionDays)
            .ToString("yyyy-MM-dd'T'HH:mm:sszzz", CultureInfo.InvariantCulture);
        var expired = Execute(db, tx, """
            UPDATE change_requests SET status='failed',blob=NULL,result='The pending review expired.'
            WHERE status='pending' AND created_at<$p0
            AND NOT EXISTS(SELECT 1 FROM editor_intents WHERE request=change_requests.id AND status='running')
            """, pendingCutoff);
        if (expired > 0)
            Audit(db, tx, "admin", "expire_pending", "applied", null, null, detail: Api.Value(new { expired }));
        Execute(db, tx, "DELETE FROM change_requests WHERE status!='pending' AND created_at<$p0", change.ToString("yyyy-MM-dd'T'HH:mm:sszzz", CultureInfo.InvariantCulture));
        Execute(db, tx, "DELETE FROM editor_intents WHERE status NOT IN ('running','interrupted') AND ts<$p0", change.ToString("yyyy-MM-dd'T'HH:mm:sszzz", CultureInfo.InvariantCulture));
        var pinned = Read(db, tx, """
            SELECT blob AS name FROM change_requests WHERE status='pending' AND blob IS NOT NULL
            UNION SELECT backup AS name FROM editor_intents WHERE status='running' AND backup IS NOT NULL
            """).Select(row => (string)row["name"]!).ToHashSet(StringComparer.Ordinal);
        var retainedHistory = Read(db, tx, "SELECT DISTINCT artwork_blob FROM audit WHERE artwork_blob IS NOT NULL")
            .Select(row => (string)row["artwork_blob"]!).ToHashSet(StringComparer.Ordinal);
        tx.Commit();

        // All blob creation, attachment, effects and pruning share Mutation.
        // Protect pending attachments first, then apply the history limit only to retained audit references.
        long remaining = settings.ArtworkHistoryMaxBytes;
        foreach (var blob in new DirectoryInfo(_blobs).EnumerateFiles().OrderByDescending(file => file.LastWriteTimeUtc))
        {
            if (pinned.Contains(blob.Name))
                continue;
            if (blob.LinkTarget is null && retainedHistory.Contains(blob.Name) && blob.Length <= remaining)
                remaining -= blob.Length;
            else
                blob.Delete();
        }
        return count;
    }

    public void Dispose() => Mutation.Dispose();
}
