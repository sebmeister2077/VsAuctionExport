using System;
using System.Collections.Generic;

namespace VsAuctionExport.Config
{
    /// <summary>
    /// How the webhook request is authenticated.
    /// </summary>
    public enum AuthMode
    {
        /// <summary>No auth headers added.</summary>
        None = 0,
        /// <summary>HMAC-SHA256 over "<c>timestamp.body</c>" using <see cref="AuthConfig.HmacSecret"/>.</summary>
        Hmac = 1,
        /// <summary>Static <c>Authorization: Bearer &lt;token&gt;</c> header.</summary>
        Bearer = 2,
    }

    public sealed class AuthConfig
    {
        public AuthMode Mode { get; set; } = AuthMode.Hmac;
        public string BearerToken { get; set; } = "";
        public string HmacSecret { get; set; } = "";
    }

    public sealed class NetConfig
    {
        public int TimeoutSeconds { get; set; } = 30;
        public int MaxRetries { get; set; } = 4;
        public double BackoffSeconds { get; set; } = 2.0;
        public double MaxJitterSeconds { get; set; } = 1.5;

        /// <summary>
        /// After a spool drain stalls (webhook unreachable), wait at least this many seconds before
        /// attempting another drain, so a permanent outage doesn't hammer the endpoint every tick.
        /// </summary>
        public int FailureCooldownSeconds { get; set; } = 300;
    }

    public sealed class SpoolConfig
    {
        /// <summary>Directory (relative to ModConfig, or absolute) for failed payloads.</summary>
        public string Dir { get; set; } = "VsAuctionExport/spool";
        public int MaxFiles { get; set; } = 200;

        /// <summary>Total spool byte budget; oldest files are dropped when exceeded. 0 = no byte cap.</summary>
        public long MaxBytes { get; set; } = 256L * 1024 * 1024;

        /// <summary>Gzip spooled payloads on disk to save space.</summary>
        public bool CompressOnDisk { get; set; } = true;

        /// <summary>Max files kept in the dead-letter folder (payloads the webhook permanently rejected).</summary>
        public int DeadLetterMaxFiles { get; set; } = 100;
    }

    /// <summary>
    /// Field-level privacy / inclusion controls. Every auction is always recorded (all states),
    /// but which columns leave the server is governed here.
    /// </summary>
    public sealed class FieldsConfig
    {
        public bool IncludeSellerIdentity { get; set; } = true;
        public bool IncludeBuyerIdentity { get; set; } = true;

        /// <summary>Replace included player names/UIDs with a stable salted hash instead of plaintext.</summary>
        public bool AnonymizeUsers { get; set; } = false;

        /// <summary>Salt for user anonymization. Auto-generated on first run if empty.</summary>
        public string AnonymizationSalt { get; set; } = "";

        public bool IncludeTraderLocations { get; set; } = true;
        public bool IncludePrices { get; set; } = true;
        public bool IncludeTimestamps { get; set; } = true;
        public bool IncludeItemAttributes { get; set; } = true;

        /// <summary>Include the full ItemStack bytes as hex (needed for offline item resolution).</summary>
        public bool IncludeRawItemHex { get; set; } = true;

        /// <summary>
        /// Which auction states to export. Empty or null = all states. Values match
        /// <c>EnumAuctionState</c>: Active, Sold, SoldRetrieved, Expired.
        /// </summary>
        public List<string> States { get; set; } = new List<string>();
    }

    /// <summary>
    /// Root mod configuration. Persisted as <c>ModConfig/VsAuctionExport.json</c>.
    /// </summary>
    public sealed class ExportConfig
    {
        public bool Enabled { get; set; } = true;

        /// <summary>Destination webhook. HTTPS required unless <see cref="AllowInsecureHttp"/>.</summary>
        public string WebhookUrl { get; set; } = "";

        public bool AllowInsecureHttp { get; set; } = false;

        /// <summary>Identifier for this server, included in the envelope. Auto-set if empty.</summary>
        public string ServerId { get; set; } = "";

        /// <summary>Display name sent with each snapshot. Empty = the server's own configured name.</summary>
        public string ServerName { get; set; } = "";

        /// <summary>Rolling interval between snapshots, in real hours. Default daily.</summary>
        public double IntervalHours { get; set; } = 24.0;

        /// <summary>
        /// If &gt;= 0, snapshot at this fixed UTC hour (0-23) each day instead of a rolling
        /// interval. -1 disables fixed-hour scheduling and uses <see cref="IntervalHours"/>.
        /// </summary>
        public int PostAtUtcHour { get; set; } = -1;

        public AuthConfig Auth { get; set; } = new AuthConfig();
        public NetConfig Net { get; set; } = new NetConfig();
        public SpoolConfig Spool { get; set; } = new SpoolConfig();
        public FieldsConfig Fields { get; set; } = new FieldsConfig();

        /// <summary>Clamp values into safe ranges. Returns true if anything was changed.</summary>
        public bool Sanitize()
        {
            bool changed = false;

            if (Net == null) { Net = new NetConfig(); changed = true; }
            if (Auth == null) { Auth = new AuthConfig(); changed = true; }
            if (Spool == null) { Spool = new SpoolConfig(); changed = true; }
            if (Fields == null) { Fields = new FieldsConfig(); changed = true; }

            if (IntervalHours < 0.1) { IntervalHours = 0.1; changed = true; }
            if (PostAtUtcHour < -1) { PostAtUtcHour = -1; changed = true; }
            if (PostAtUtcHour > 23) { PostAtUtcHour = 23; changed = true; }

            if (Net.TimeoutSeconds < 1) { Net.TimeoutSeconds = 1; changed = true; }
            if (Net.MaxRetries < 0) { Net.MaxRetries = 0; changed = true; }
            if (Net.BackoffSeconds < 0) { Net.BackoffSeconds = 0; changed = true; }
            if (Net.MaxJitterSeconds < 0) { Net.MaxJitterSeconds = 0; changed = true; }
            if (Net.FailureCooldownSeconds < 0) { Net.FailureCooldownSeconds = 0; changed = true; }

            if (Spool.MaxFiles < 1) { Spool.MaxFiles = 1; changed = true; }
            if (Spool.MaxBytes < 0) { Spool.MaxBytes = 0; changed = true; }
            if (Spool.DeadLetterMaxFiles < 0) { Spool.DeadLetterMaxFiles = 0; changed = true; }
            if (string.IsNullOrWhiteSpace(Spool.Dir)) { Spool.Dir = "VsAuctionExport/spool"; changed = true; }

            if (Fields.States == null) { Fields.States = new List<string>(); changed = true; }

            if (string.IsNullOrEmpty(ServerId)) { ServerId = Guid.NewGuid().ToString("N"); changed = true; }

            if (Fields.AnonymizeUsers && string.IsNullOrEmpty(Fields.AnonymizationSalt))
            {
                Fields.AnonymizationSalt = Guid.NewGuid().ToString("N");
                changed = true;
            }

            return changed;
        }
    }
}
