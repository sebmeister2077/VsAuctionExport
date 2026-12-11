using System;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Vintagestory.API.Common;
using VsAuctionExport.Config;

namespace VsAuctionExport.Net
{
    /// <summary>Outcome of a spool drain pass.</summary>
    public enum DrainResult
    {
        /// <summary>No spooled payloads were pending.</summary>
        NothingToDo,
        /// <summary>Every pending payload was delivered (or dead-lettered) — the spool is empty of deliverables.</summary>
        AllDelivered,
        /// <summary>A transient failure stopped the drain; payloads remain for the next attempt.</summary>
        Stalled,
    }

    /// <summary>Point-in-time counts for status reporting.</summary>
    public readonly struct SpoolStats
    {
        public int PendingCount { get; }
        public long PendingBytes { get; }
        public int DeadLetterCount { get; }

        public SpoolStats(int pendingCount, long pendingBytes, int deadLetterCount)
        {
            PendingCount = pendingCount;
            PendingBytes = pendingBytes;
            DeadLetterCount = deadLetterCount;
        }
    }

    /// <summary>
    /// Disk fallback for payloads that could not be delivered. Failed snapshots are written to the
    /// spool directory and re-posted oldest-first on the next cycle / on startup.
    ///
    /// Durability rules:
    /// <list type="bullet">
    /// <item>Bounded by both a file count cap (<c>Spool.MaxFiles</c>) and a byte budget
    /// (<c>Spool.MaxBytes</c>); the oldest files are dropped first.</item>
    /// <item>Payloads the webhook permanently rejects (persistent 4xx) or that are unreadable are
    /// moved to a <c>dead/</c> sub-folder so one poison payload cannot block the whole queue
    /// (head-of-line blocking).</item>
    /// <item>Optionally gzipped on disk (<c>Spool.CompressOnDisk</c>).</item>
    /// </list>
    /// </summary>
    public sealed class Spooler
    {
        private const string PlainSuffix = ".json.spool";
        private const string GzSuffix = ".json.gz.spool";

        private readonly ExportConfig _config;
        private readonly WebhookClient _client;
        private readonly ILogger _logger;
        private readonly string _spoolDir;
        private readonly string _deadDir;

        public Spooler(ExportConfig config, WebhookClient client, ILogger logger, string modConfigDir)
        {
            _config = config;
            _client = client;
            _logger = logger;

            string dir = _config.Spool.Dir;
            _spoolDir = Path.IsPathRooted(dir) ? dir : Path.Combine(modConfigDir, dir);
            _deadDir = Path.Combine(_spoolDir, "dead");
        }

        /// <summary>Persist a transiently-undelivered payload to disk for later retry. Returns false if it could not be written.</summary>
        public bool Spool(byte[] rawJson, string snapshotId)
        {
            try
            {
                Directory.CreateDirectory(_spoolDir);
                string path = Path.Combine(_spoolDir, BuildFileName(snapshotId));
                WritePayload(path, rawJson);
                _logger.Notification("[vsauctionexport] Spooled undelivered snapshot to {0}", path);
                EnforceCap();
                return true;
            }
            catch (Exception ex)
            {
                _logger.Error("[vsauctionexport] Failed to spool payload: {0}", ex);
                return false;
            }
        }

        /// <summary>
        /// Set aside a payload the webhook permanently rejected. It is kept for inspection but never
        /// retried, so it cannot wedge the delivery queue. Returns false if it could not be written.
        /// </summary>
        public bool DeadLetter(byte[] rawJson, string snapshotId)
        {
            try
            {
                Directory.CreateDirectory(_deadDir);
                string path = Path.Combine(_deadDir, BuildFileName(snapshotId));
                WritePayload(path, rawJson);
                _logger.Warning("[vsauctionexport] Dead-lettered snapshot {0} (permanently rejected).", snapshotId);
                EnforceDeadLetterCap();
                return true;
            }
            catch (Exception ex)
            {
                _logger.Error("[vsauctionexport] Failed to dead-letter payload: {0}", ex);
                return false;
            }
        }

        /// <summary>
        /// Re-post pending payloads oldest-first. Delivered files are deleted, permanently-rejected /
        /// corrupt files are dead-lettered, and the first transient failure stops the pass.
        /// </summary>
        public async Task<DrainResult> DrainAsync(CancellationToken ct)
        {
            string[] files;
            try { files = EnumeratePending(); }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Could not enumerate spool: {0}", ex.Message);
                return DrainResult.Stalled;
            }

            if (files.Length == 0) return DrainResult.NothingToDo;

            foreach (string file in files)
            {
                if (ct.IsCancellationRequested) return DrainResult.Stalled;

                byte[]? rawJson = ReadPayload(file);
                if (rawJson == null)
                {
                    // Unreadable/corrupt — get it out of the way so it can't block the queue.
                    MoveToDeadLetter(file);
                    continue;
                }

                string snapshotId = ExtractSnapshotId(file);
                PostOutcome outcome = await _client.PostAsync(rawJson, snapshotId, ct);
                switch (outcome)
                {
                    case PostOutcome.Delivered:
                        TryDelete(file);
                        _logger.Notification("[vsauctionexport] Drained spooled snapshot {0}", Path.GetFileName(file));
                        break;

                    case PostOutcome.Rejected:
                        MoveToDeadLetter(file);
                        break;

                    default: // TransientFailure
                        _logger.Notification("[vsauctionexport] Spool drain paused; {0} still undelivered.", Path.GetFileName(file));
                        return DrainResult.Stalled;
                }
            }

            return DrainResult.AllDelivered;
        }

        /// <summary>Snapshot of the current spool / dead-letter counts for status reporting.</summary>
        public SpoolStats GetStats()
        {
            int pending = 0;
            long bytes = 0;
            int dead = 0;
            try
            {
                foreach (string f in EnumeratePending())
                {
                    pending++;
                    try { bytes += new FileInfo(f).Length; } catch { /* ignore */ }
                }
                if (Directory.Exists(_deadDir)) dead = Directory.GetFiles(_deadDir).Length;
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Could not read spool stats: {0}", ex.Message);
            }
            return new SpoolStats(pending, bytes, dead);
        }

        private void EnforceCap()
        {
            try
            {
                var files = EnumeratePending().ToList();

                int excess = files.Count - _config.Spool.MaxFiles;
                for (int i = 0; i < excess; i++)
                {
                    _logger.Warning("[vsauctionexport] Spool file cap reached; dropped oldest {0}", Path.GetFileName(files[i]));
                    TryDelete(files[i]);
                }
                if (excess > 0) files = files.Skip(excess).ToList();

                if (_config.Spool.MaxBytes > 0 && files.Count > 0)
                {
                    var sizes = files.Select(f => { try { return new FileInfo(f).Length; } catch { return 0L; } }).ToList();
                    long total = sizes.Sum();
                    int idx = 0;
                    while (total > _config.Spool.MaxBytes && idx < files.Count)
                    {
                        _logger.Warning("[vsauctionexport] Spool byte budget exceeded; dropped oldest {0}", Path.GetFileName(files[idx]));
                        TryDelete(files[idx]);
                        total -= sizes[idx];
                        idx++;
                    }
                }
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Failed to enforce spool cap: {0}", ex.Message);
            }
        }

        private void EnforceDeadLetterCap()
        {
            try
            {
                if (!Directory.Exists(_deadDir)) return;
                var files = Directory.GetFiles(_deadDir).OrderBy(f => f, StringComparer.Ordinal).ToList();
                int excess = files.Count - _config.Spool.DeadLetterMaxFiles;
                for (int i = 0; i < excess; i++) TryDelete(files[i]);
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Failed to enforce dead-letter cap: {0}", ex.Message);
            }
        }

        private void MoveToDeadLetter(string file)
        {
            try
            {
                Directory.CreateDirectory(_deadDir);
                string dest = Path.Combine(_deadDir, Path.GetFileName(file));
                if (File.Exists(dest)) File.Delete(dest);
                File.Move(file, dest);
                _logger.Warning("[vsauctionexport] Dead-lettered {0}.", Path.GetFileName(file));
                EnforceDeadLetterCap();
            }
            catch (Exception ex)
            {
                _logger.Error("[vsauctionexport] Failed to dead-letter {0}: {1}. Deleting to unblock queue.", Path.GetFileName(file), ex.Message);
                TryDelete(file);
            }
        }

        private string[] EnumeratePending()
        {
            if (!Directory.Exists(_spoolDir)) return Array.Empty<string>();
            return Directory.GetFiles(_spoolDir)
                .Where(f => f.EndsWith(PlainSuffix, StringComparison.Ordinal) || f.EndsWith(GzSuffix, StringComparison.Ordinal))
                .OrderBy(f => f, StringComparer.Ordinal)
                .ToArray();
        }

        private byte[]? ReadPayload(string file)
        {
            try
            {
                byte[] bytes = File.ReadAllBytes(file);
                return file.EndsWith(GzSuffix, StringComparison.Ordinal) ? Gunzip(bytes) : bytes;
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Could not read spool file {0}: {1}", Path.GetFileName(file), ex.Message);
                return null;
            }
        }

        private void WritePayload(string path, byte[] rawJson)
        {
            byte[] data = _config.Spool.CompressOnDisk ? Gzip(rawJson) : rawJson;
            File.WriteAllBytes(path, data);
        }

        private string BuildFileName(string snapshotId)
        {
            string safeId = MakeSafe(snapshotId);
            string stamp = DateTime.UtcNow.ToString("yyyyMMddTHHmmssfff", CultureInfo.InvariantCulture);
            string suffix = _config.Spool.CompressOnDisk ? GzSuffix : PlainSuffix;
            return $"{stamp}_{safeId}{suffix}";
        }

        private void TryDelete(string file)
        {
            try { File.Delete(file); }
            catch (Exception ex) { _logger.Warning("[vsauctionexport] Could not delete {0}: {1}", Path.GetFileName(file), ex.Message); }
        }

        private static string ExtractSnapshotId(string path)
        {
            string name = Path.GetFileName(path);
            if (name.EndsWith(GzSuffix, StringComparison.Ordinal))
                name = name.Substring(0, name.Length - GzSuffix.Length);
            else if (name.EndsWith(PlainSuffix, StringComparison.Ordinal))
                name = name.Substring(0, name.Length - PlainSuffix.Length);
            int us = name.IndexOf('_');
            return us >= 0 && us + 1 < name.Length ? name.Substring(us + 1) : name;
        }

        private static string MakeSafe(string value)
        {
            if (string.IsNullOrEmpty(value)) return "snapshot";
            foreach (char c in Path.GetInvalidFileNameChars()) value = value.Replace(c, '-');
            return value;
        }

        private static byte[] Gzip(byte[] data)
        {
            using var ms = new MemoryStream();
            using (var gz = new GZipStream(ms, CompressionLevel.Optimal, leaveOpen: true))
            {
                gz.Write(data, 0, data.Length);
            }
            return ms.ToArray();
        }

        private static byte[] Gunzip(byte[] data)
        {
            using var input = new MemoryStream(data);
            using var gz = new GZipStream(input, CompressionMode.Decompress);
            using var output = new MemoryStream();
            gz.CopyTo(output);
            return output.ToArray();
        }
    }
}
