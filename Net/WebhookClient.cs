using System;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Vintagestory.API.Common;
using VsAuctionExport.Config;

namespace VsAuctionExport.Net
{
    /// <summary>Result of a delivery attempt.</summary>
    public enum PostOutcome
    {
        /// <summary>The webhook accepted the payload (2xx).</summary>
        Delivered,
        /// <summary>Transient failure (network, timeout, 5xx, 408/429, bad config) — retry later.</summary>
        TransientFailure,
        /// <summary>Permanent rejection (4xx) — retrying the same payload will never succeed.</summary>
        Rejected,
    }

    /// <summary>
    /// Posts a snapshot payload to the configured webhook: gzips the body, attaches auth headers
    /// (HMAC-SHA256 or Bearer), enforces HTTPS, and retries with exponential backoff + jitter.
    /// Never throws.
    /// </summary>
    public sealed class WebhookClient
    {
        // One shared client for connection reuse. Per-attempt timeout applied via CancellationToken.
        private static readonly HttpClient Http = new HttpClient
        {
            Timeout = Timeout.InfiniteTimeSpan,
        };

        private readonly ExportConfig _config;
        private readonly ILogger _logger;

        public WebhookClient(ExportConfig config, ILogger logger)
        {
            _config = config;
            _logger = logger;
        }

        /// <summary>
        /// POST the given UTF-8 JSON with retries. <paramref name="rawJson"/> is the uncompressed
        /// body; it is gzipped on the wire and is what the HMAC signature is computed over.
        /// </summary>
        public async Task<PostOutcome> PostAsync(byte[] rawJson, string snapshotId, CancellationToken ct)
        {
            if (!TryValidateUrl(out Uri? uri) || uri == null) return PostOutcome.TransientFailure;

            byte[] gzipped = Gzip(rawJson);
            int attempts = Math.Max(1, _config.Net.MaxRetries + 1);

            for (int attempt = 1; attempt <= attempts; attempt++)
            {
                if (ct.IsCancellationRequested) return PostOutcome.TransientFailure;

                try
                {
                    if (await TrySendAsync(uri, rawJson, gzipped, snapshotId, ct)) return PostOutcome.Delivered;
                }
                catch (OperationCanceledException) when (ct.IsCancellationRequested)
                {
                    return PostOutcome.TransientFailure;
                }
                catch (NonRetryableException ex)
                {
                    _logger.Error("[vsauctionexport] Webhook rejected payload permanently: {0}. Not retrying.", ex.Message);
                    return PostOutcome.Rejected;
                }
                catch (Exception ex)
                {
                    _logger.Warning("[vsauctionexport] POST attempt {0}/{1} failed: {2}", attempt, attempts, ex.Message);
                }

                if (attempt < attempts)
                {
                    TimeSpan delay = BackoffDelay(attempt);
                    try { await Task.Delay(delay, ct); }
                    catch (OperationCanceledException) { return PostOutcome.TransientFailure; }
                }
            }

            return PostOutcome.TransientFailure;
        }

        private async Task<bool> TrySendAsync(Uri uri, byte[] rawJson, byte[] gzipped, string snapshotId, CancellationToken ct)
        {
            using var req = new HttpRequestMessage(HttpMethod.Post, uri);
            var content = new ByteArrayContent(gzipped);
            content.Headers.ContentType = new MediaTypeHeaderValue("application/json") { CharSet = "utf-8" };
            content.Headers.ContentEncoding.Add("gzip");
            req.Content = content;

            ApplyAuthHeaders(req, rawJson, snapshotId);

            using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeoutCts.CancelAfter(TimeSpan.FromSeconds(_config.Net.TimeoutSeconds));

            using HttpResponseMessage resp = await Http.SendAsync(req, HttpCompletionOption.ResponseHeadersRead, timeoutCts.Token);

            if (resp.IsSuccessStatusCode) return true;

            int code = (int)resp.StatusCode;
            _logger.Warning("[vsauctionexport] Webhook returned HTTP {0}.", code);
            // 4xx (except 408/429) are not retryable — signal caller to stop by throwing is wrong;
            // instead treat them as a failed attempt that won't succeed, so short-circuit retries.
            if (code >= 400 && code < 500 && code != 408 && code != 429)
            {
                throw new NonRetryableException(code);
            }
            return false;
        }

        private void ApplyAuthHeaders(HttpRequestMessage req, byte[] rawJson, string snapshotId)
        {
            req.Headers.TryAddWithoutValidation("X-Snapshot-Id", snapshotId);

            switch (_config.Auth.Mode)
            {
                case AuthMode.Bearer:
                    if (!string.IsNullOrEmpty(_config.Auth.BearerToken))
                        req.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _config.Auth.BearerToken);
                    break;

                case AuthMode.Hmac:
                    string ts = DateTimeOffset.UtcNow.ToUnixTimeSeconds().ToString(CultureInfo.InvariantCulture);
                    string sig = ComputeHmac(_config.Auth.HmacSecret ?? "", ts, rawJson);
                    req.Headers.TryAddWithoutValidation("X-Timestamp", ts);
                    req.Headers.TryAddWithoutValidation("X-Signature", "sha256=" + sig);
                    break;

                case AuthMode.None:
                default:
                    break;
            }
        }

        private static string ComputeHmac(string secret, string timestamp, byte[] rawJson)
        {
            using var hmac = new HMACSHA256(Encoding.UTF8.GetBytes(secret));
            // signed content = "<timestamp>." + rawJson (uncompressed body)
            byte[] prefix = Encoding.UTF8.GetBytes(timestamp + ".");
            hmac.TransformBlock(prefix, 0, prefix.Length, null, 0);
            hmac.TransformFinalBlock(rawJson, 0, rawJson.Length);
            byte[] hash = hmac.Hash!;
            var sb = new StringBuilder(hash.Length * 2);
            foreach (byte b in hash) sb.Append(b.ToString("x2", CultureInfo.InvariantCulture));
            return sb.ToString();
        }

        private bool TryValidateUrl(out Uri? uri)
        {
            uri = null;
            if (string.IsNullOrWhiteSpace(_config.WebhookUrl))
            {
                _logger.Warning("[vsauctionexport] No WebhookUrl configured; skipping post.");
                return false;
            }
            if (!Uri.TryCreate(_config.WebhookUrl, UriKind.Absolute, out uri))
            {
                _logger.Error("[vsauctionexport] WebhookUrl is not a valid absolute URL.");
                return false;
            }
            bool isHttps = uri.Scheme == Uri.UriSchemeHttps;
            if (!isHttps && !_config.AllowInsecureHttp)
            {
                _logger.Error("[vsauctionexport] WebhookUrl is not HTTPS and AllowInsecureHttp is false; refusing to send.");
                uri = null;
                return false;
            }
            return true;
        }

        private TimeSpan BackoffDelay(int attempt)
        {
            double baseSeconds = _config.Net.BackoffSeconds * Math.Pow(2, attempt - 1);
            double jitter = Random.Shared.NextDouble() * _config.Net.MaxJitterSeconds;
            return TimeSpan.FromSeconds(baseSeconds + jitter);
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

        private sealed class NonRetryableException : Exception
        {
            public NonRetryableException(int code) : base("Non-retryable HTTP " + code) { }
        }
    }
}
