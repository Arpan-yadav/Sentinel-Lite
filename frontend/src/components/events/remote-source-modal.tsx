"use client";

import { useState } from "react";
import { api } from "@/lib/api";
import {
  Globe,
  X,
  Plug,
  CheckCircle2,
  AlertTriangle,
  Loader2,
  Eye,
  Database,
  ChevronDown,
  ChevronRight,
  Wifi,
  WifiOff,
  Info,
  Code2,
} from "lucide-react";

interface RemoteSourceModalProps {
  isOpen: boolean;
  onClose: () => void;
  onIngested?: () => void;
}

type AuthType = "none" | "bearer" | "api_key" | "basic";
type FormatType = "auto" | "json" | "ndjson" | "csv";

interface TestResult {
  status: string;
  http_status_code: number;
  content_type: string;
  response_size_bytes: number;
  preview_snippet: string;
  message: string;
}

interface FetchResult {
  status: string;
  source_url: string;
  source_label: string;
  preview_only: boolean;
  ingested: boolean;
  events_inserted?: number;
  summary: {
    source_label: string;
    total_raw_records: number;
    records_mapped: number;
    records_skipped: number;
    unique_source_ips: number;
    unique_dest_ips: number;
    event_type_distribution: Record<string, number>;
    protocol_distribution: Record<string, number>;
    top_event_type: string;
  };
  sample_records: Array<{
    timestamp: string;
    source_ip: string;
    dest_ip: string;
    source_port: number;
    dest_port: number;
    protocol: string;
    event_type: string;
  }>;
  message: string;
}

const PRESET_SOURCES = [
  {
    label: "AI Lead OS — Activity Logs",
    url: "",
    placeholder: "https://your-ai-lead-os.vercel.app/api/logs",
    auth_type: "bearer" as AuthType,
    description: "Fetch JSON activity logs from AI Lead OS project API",
    records_path: "",
    format: "json" as FormatType,
    field_map: { event_type: "action", source_ip: "client_ip", timestamp: "created_at" },
  },
  {
    label: "Generic REST API (JSON Array)",
    url: "",
    placeholder: "https://your-api.com/api/v1/logs",
    auth_type: "bearer" as AuthType,
    description: "Any REST endpoint returning an array of log objects",
    records_path: "",
    format: "auto" as FormatType,
    field_map: {},
  },
  {
    label: "Generic REST API (Nested JSON)",
    url: "",
    placeholder: "https://your-api.com/api/events",
    auth_type: "bearer" as AuthType,
    description: 'API returning {"data": {"logs": [...]}} style response',
    records_path: "data.logs",
    format: "json" as FormatType,
    field_map: {},
  },
  {
    label: "CSV Endpoint / Static File",
    url: "",
    placeholder: "https://your-server.com/logs/export.csv",
    auth_type: "none" as AuthType,
    description: "CSV file or endpoint with headers row",
    records_path: "",
    format: "csv" as FormatType,
    field_map: {},
  },
  {
    label: "NDJSON / Newline-delimited Logs",
    url: "",
    placeholder: "https://your-server.com/logs/stream",
    auth_type: "api_key" as AuthType,
    description: "One JSON object per line (Loki, Elasticsearch export, etc.)",
    records_path: "",
    format: "ndjson" as FormatType,
    field_map: {},
  },
];

export function RemoteSourceModal({ isOpen, onClose, onIngested }: RemoteSourceModalProps) {
  const [url, setUrl] = useState("");
  const [sourceLabel, setSourceLabel] = useState("external-server");
  const [authType, setAuthType] = useState<AuthType>("none");
  const [authToken, setAuthToken] = useState("");
  const [authHeader, setAuthHeader] = useState("Authorization");
  const [basicUser, setBasicUser] = useState("");
  const [basicPass, setBasicPass] = useState("");
  const [format, setFormat] = useState<FormatType>("auto");
  const [recordsPath, setRecordsPath] = useState("");
  const [maxRecords, setMaxRecords] = useState(1000);
  const [fieldMapRaw, setFieldMapRaw] = useState("");
  const [ingestIntoDb, setIngestIntoDb] = useState(false);
  const [previewOnly, setPreviewOnly] = useState(true);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [selectedPreset, setSelectedPreset] = useState<number | null>(null);

  const [testing, setTesting] = useState(false);
  const [fetching, setFetching] = useState(false);
  const [testResult, setTestResult] = useState<TestResult | null>(null);
  const [fetchResult, setFetchResult] = useState<FetchResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (!isOpen) return null;

  const applyPreset = (idx: number) => {
    const p = PRESET_SOURCES[idx];
    setSelectedPreset(idx);
    setAuthType(p.auth_type);
    setFormat(p.format);
    setRecordsPath(p.records_path);
    setFieldMapRaw(Object.keys(p.field_map).length ? JSON.stringify(p.field_map, null, 2) : "");
    setSourceLabel(p.label.toLowerCase().replace(/\s+/g, "-").replace(/[^a-z0-9-]/g, ""));
    setTestResult(null);
    setFetchResult(null);
    setError(null);
  };

  const parseFieldMap = (): Record<string, string> => {
    if (!fieldMapRaw.trim()) return {};
    try {
      return JSON.parse(fieldMapRaw);
    } catch {
      return {};
    }
  };

  const handleTest = async () => {
    if (!url.trim()) { setError("Please enter a URL first."); return; }
    setTesting(true); setError(null); setTestResult(null);
    try {
      const res = await api.post<TestResult>("/remote-sources/test-connection", {
        url: url.trim(),
        auth_type: authType,
        auth_token: authToken || null,
        auth_header: authHeader || "Authorization",
        basic_username: basicUser || null,
        basic_password: basicPass || null,
        timeout_seconds: 15,
      });
      setTestResult(res.data);
    } catch (e: unknown) {
      const msg = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      setError(msg || "Connection test failed. Check the URL and auth settings.");
    } finally {
      setTesting(false);
    }
  };

  const handleFetch = async () => {
    if (!url.trim()) { setError("Please enter a URL first."); return; }
    setFetching(true); setError(null); setFetchResult(null);
    try {
      const res = await api.post<FetchResult>("/remote-sources/fetch-ingest", {
        url: url.trim(),
        source_label: sourceLabel || "external-server",
        auth_type: authType,
        auth_token: authToken || null,
        auth_header: authHeader || "Authorization",
        basic_username: basicUser || null,
        basic_password: basicPass || null,
        response_format: format,
        records_path: recordsPath || null,
        max_records: maxRecords,
        field_map: parseFieldMap(),
        preview_only: previewOnly,
        ingest_into_db: ingestIntoDb,
        timeout_seconds: 30,
      });
      setFetchResult(res.data);
      if (res.data.ingested) onIngested?.();
    } catch (e: unknown) {
      const msg = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      setError(msg || "Failed to fetch logs from remote server.");
    } finally {
      setFetching(false);
    }
  };

  const reset = () => {
    setFetchResult(null); setTestResult(null); setError(null);
    setSelectedPreset(null); setUrl(""); setAuthToken("");
    setFieldMapRaw(""); setIngestIntoDb(false); setPreviewOnly(true);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-950/80 backdrop-blur-sm animate-in fade-in duration-200">
      <div className="w-full max-w-3xl bg-(--background-card) border border-(--border) rounded-2xl shadow-2xl max-h-[92vh] overflow-y-auto">

        {/* Header */}
        <div className="flex items-center justify-between p-5 border-b border-(--border)">
          <div className="flex items-center gap-3">
            <div className="p-2.5 rounded-xl bg-blue-500/10 border border-blue-500/20 text-blue-400">
              <Globe className="h-5 w-5" />
            </div>
            <div>
              <h2 className="text-base font-bold text-(--foreground) font-mono">Connect External Server</h2>
              <p className="text-xs text-(--foreground-muted) font-mono mt-0.5">
                Fetch security logs from any REST API, CSV endpoint, or NDJSON stream
              </p>
            </div>
          </div>
          <button onClick={onClose} className="p-1.5 rounded-lg text-(--foreground-muted) hover:text-(--foreground) hover:bg-(--background-muted) transition-colors cursor-pointer">
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="p-5 space-y-5">

          {/* Quick presets */}
          <div className="space-y-2">
            <p className="text-xs font-bold font-mono text-(--foreground-muted) uppercase tracking-wide">Quick Presets</p>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              {PRESET_SOURCES.map((p, idx) => (
                <button
                  key={idx}
                  onClick={() => applyPreset(idx)}
                  className={`text-left px-3 py-2.5 rounded-xl border text-xs font-mono transition-all cursor-pointer ${
                    selectedPreset === idx
                      ? "border-blue-500 bg-blue-500/10 text-blue-400"
                      : "border-(--border) bg-(--background-muted) text-(--foreground-muted) hover:border-blue-500/50 hover:text-(--foreground)"
                  }`}
                >
                  <div className="font-semibold text-(--foreground)">{p.label}</div>
                  <div className="text-[11px] mt-0.5 opacity-70">{p.description}</div>
                </button>
              ))}
            </div>
          </div>

          {/* URL input */}
          <div className="space-y-1.5">
            <label className="text-xs font-bold font-mono text-(--foreground-muted) uppercase tracking-wide">
              Remote Endpoint URL *
            </label>
            <input
              type="url"
              value={url}
              onChange={(e) => { setUrl(e.target.value); setTestResult(null); }}
              placeholder={selectedPreset !== null ? PRESET_SOURCES[selectedPreset].placeholder : "https://your-server.com/api/logs"}
              className="w-full px-3.5 py-2.5 rounded-xl bg-(--background-muted) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground) transition-colors"
            />
          </div>

          {/* Source label */}
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <label className="text-xs font-bold font-mono text-(--foreground-muted) uppercase tracking-wide">Source Label</label>
              <input
                type="text"
                value={sourceLabel}
                onChange={(e) => setSourceLabel(e.target.value)}
                placeholder="ai-lead-os"
                className="w-full px-3.5 py-2 rounded-xl bg-(--background-muted) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground) transition-colors"
              />
            </div>
            <div className="space-y-1.5">
              <label className="text-xs font-bold font-mono text-(--foreground-muted) uppercase tracking-wide">Max Records</label>
              <input
                type="number"
                value={maxRecords}
                onChange={(e) => setMaxRecords(Number(e.target.value))}
                min={1} max={50000}
                className="w-full px-3.5 py-2 rounded-xl bg-(--background-muted) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground) transition-colors"
              />
            </div>
          </div>

          {/* Auth */}
          <div className="p-4 rounded-xl bg-(--background-muted)/60 border border-(--border) space-y-3">
            <p className="text-xs font-bold font-mono text-(--foreground-muted) uppercase tracking-wide">Authentication</p>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <label className="text-[11px] font-mono text-(--foreground-muted)">Auth Type</label>
                <select
                  value={authType}
                  onChange={(e) => setAuthType(e.target.value as AuthType)}
                  className="w-full px-3 py-2 rounded-lg bg-(--background-card) border border-(--border) text-xs font-mono text-(--foreground) focus:outline-none focus:border-blue-500 cursor-pointer"
                >
                  <option value="none">No Auth (Public)</option>
                  <option value="bearer">Bearer Token (JWT)</option>
                  <option value="api_key">API Key Header</option>
                  <option value="basic">Basic Auth</option>
                </select>
              </div>
              {(authType === "bearer" || authType === "api_key") && (
                <div className="space-y-1.5">
                  <label className="text-[11px] font-mono text-(--foreground-muted)">
                    {authType === "bearer" ? "Bearer Token" : "API Key Value"}
                  </label>
                  <input
                    type="password"
                    value={authToken}
                    onChange={(e) => setAuthToken(e.target.value)}
                    placeholder={authType === "bearer" ? "eyJhbGciOiJIUzI1NiJ9..." : "sk-xxxxx"}
                    className="w-full px-3 py-2 rounded-lg bg-(--background-card) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground)"
                  />
                </div>
              )}
              {authType === "api_key" && (
                <div className="space-y-1.5">
                  <label className="text-[11px] font-mono text-(--foreground-muted)">Header Name</label>
                  <input
                    type="text"
                    value={authHeader}
                    onChange={(e) => setAuthHeader(e.target.value)}
                    placeholder="X-API-Key"
                    className="w-full px-3 py-2 rounded-lg bg-(--background-card) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground)"
                  />
                </div>
              )}
              {authType === "basic" && (
                <>
                  <div className="space-y-1.5">
                    <label className="text-[11px] font-mono text-(--foreground-muted)">Username</label>
                    <input type="text" value={basicUser} onChange={(e) => setBasicUser(e.target.value)}
                      className="w-full px-3 py-2 rounded-lg bg-(--background-card) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground)" />
                  </div>
                  <div className="space-y-1.5">
                    <label className="text-[11px] font-mono text-(--foreground-muted)">Password</label>
                    <input type="password" value={basicPass} onChange={(e) => setBasicPass(e.target.value)}
                      className="w-full px-3 py-2 rounded-lg bg-(--background-card) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground)" />
                  </div>
                </>
              )}
            </div>
          </div>

          {/* Advanced settings */}
          <div className="border border-(--border) rounded-xl overflow-hidden">
            <button
              onClick={() => setShowAdvanced((v) => !v)}
              className="w-full flex items-center justify-between px-4 py-3 bg-(--background-muted)/50 text-xs font-mono font-bold text-(--foreground-muted) hover:text-(--foreground) transition-colors cursor-pointer"
            >
              <span className="flex items-center gap-2"><Code2 className="h-3.5 w-3.5" /> Advanced: Format & Field Mapping</span>
              {showAdvanced ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            </button>
            {showAdvanced && (
              <div className="p-4 space-y-3 border-t border-(--border)">
                <div className="grid grid-cols-2 gap-3">
                  <div className="space-y-1.5">
                    <label className="text-[11px] font-mono text-(--foreground-muted)">Response Format</label>
                    <select value={format} onChange={(e) => setFormat(e.target.value as FormatType)}
                      className="w-full px-3 py-2 rounded-lg bg-(--background-muted) border border-(--border) text-xs font-mono text-(--foreground) focus:outline-none focus:border-blue-500 cursor-pointer">
                      <option value="auto">Auto-detect</option>
                      <option value="json">JSON</option>
                      <option value="ndjson">NDJSON (Newline-delimited)</option>
                      <option value="csv">CSV</option>
                    </select>
                  </div>
                  <div className="space-y-1.5">
                    <label className="text-[11px] font-mono text-(--foreground-muted)">Records Path (JSON only)</label>
                    <input type="text" value={recordsPath} onChange={(e) => setRecordsPath(e.target.value)}
                      placeholder="data.logs  or  results.events"
                      className="w-full px-3 py-2 rounded-lg bg-(--background-muted) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground)" />
                  </div>
                </div>
                <div className="space-y-1.5">
                  <label className="text-[11px] font-mono text-(--foreground-muted) flex items-center gap-1">
                    <Info className="h-3 w-3" />
                    Field Map (JSON) — map SentinelLite fields → your column names
                  </label>
                  <textarea
                    value={fieldMapRaw}
                    onChange={(e) => setFieldMapRaw(e.target.value)}
                    rows={4}
                    placeholder={'{\n  "source_ip": "client_ip",\n  "event_type": "action",\n  "timestamp": "created_at"\n}'}
                    className="w-full px-3 py-2 rounded-lg bg-(--background-muted) border border-(--border) focus:border-blue-500 focus:outline-none text-xs font-mono text-(--foreground) resize-none"
                  />
                  <p className="text-[10px] text-(--foreground-muted) font-mono">
                    Keys: timestamp, source_ip, dest_ip, source_port, dest_port, protocol, event_type, label
                  </p>
                </div>
              </div>
            )}
          </div>

          {/* Error */}
          {error && (
            <div className="p-3.5 rounded-xl bg-red-500/10 border border-red-500/30 text-xs font-mono text-red-400 flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0" /><span>{error}</span>
            </div>
          )}

          {/* Connection test result */}
          {testResult && (
            <div className={`p-3.5 rounded-xl border text-xs font-mono space-y-1 ${
              testResult.http_status_code < 400
                ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-400"
                : "bg-amber-500/10 border-amber-500/30 text-amber-400"
            }`}>
              <div className="flex items-center gap-2 font-bold">
                {testResult.http_status_code < 400 ? <Wifi className="h-4 w-4" /> : <WifiOff className="h-4 w-4" />}
                HTTP {testResult.http_status_code} — {testResult.message}
              </div>
              <div className="text-(--foreground-muted)">
                Content-Type: {testResult.content_type} · Size: {testResult.response_size_bytes} bytes
              </div>
              {testResult.preview_snippet && (
                <details className="mt-1">
                  <summary className="cursor-pointer text-(--foreground-muted) hover:text-(--foreground)">Response preview ↓</summary>
                  <pre className="mt-1 p-2 rounded-lg bg-(--background-muted) text-[10px] overflow-x-auto max-h-24 text-(--foreground-muted)">
                    {testResult.preview_snippet}
                  </pre>
                </details>
              )}
            </div>
          )}

          {/* Fetch result */}
          {fetchResult && (
            <div className="space-y-3 animate-in fade-in duration-300">
              {/* Status banner */}
              <div className={`p-3.5 rounded-xl border text-xs font-mono flex items-center gap-2 ${
                fetchResult.ingested
                  ? "bg-emerald-500/10 border-emerald-500/30 text-emerald-400"
                  : "bg-blue-500/10 border-blue-500/30 text-blue-400"
              }`}>
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                <span>{fetchResult.message}</span>
              </div>

              {/* Summary grid */}
              <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                {[
                  { label: "Raw Records", value: fetchResult.summary.total_raw_records.toLocaleString(), color: "text-blue-400" },
                  { label: "Mapped Events", value: fetchResult.summary.records_mapped.toLocaleString(), color: "text-emerald-400" },
                  { label: "Unique Source IPs", value: fetchResult.summary.unique_source_ips, color: "text-amber-400" },
                  { label: "Top Event Type", value: fetchResult.summary.top_event_type, color: "text-purple-400" },
                ].map((m) => (
                  <div key={m.label} className="p-3 rounded-xl bg-(--background-muted) border border-(--border) text-center">
                    <div className={`text-sm font-bold font-mono ${m.color}`}>{m.value}</div>
                    <div className="text-[10px] text-(--foreground-muted) font-mono mt-0.5">{m.label}</div>
                  </div>
                ))}
              </div>

              {/* Event type distribution */}
              {Object.keys(fetchResult.summary.event_type_distribution).length > 0 && (
                <div className="p-3 rounded-xl bg-(--background-muted) border border-(--border) text-xs font-mono">
                  <p className="font-bold text-(--foreground) mb-2">Event Type Distribution</p>
                  <div className="flex flex-wrap gap-2">
                    {Object.entries(fetchResult.summary.event_type_distribution).map(([k, v]) => (
                      <span key={k} className="px-2 py-0.5 rounded-full bg-blue-500/10 border border-blue-500/20 text-blue-400">
                        {k}: <span className="font-bold">{v}</span>
                      </span>
                    ))}
                  </div>
                </div>
              )}

              {/* Sample records table */}
              {fetchResult.sample_records.length > 0 && (
                <div className="border border-(--border) rounded-xl overflow-x-auto text-xs font-mono">
                  <table className="w-full">
                    <thead className="bg-(--background-muted) text-(--foreground-muted) text-[10px] uppercase">
                      <tr>
                        {["Source IP", "Dest IP", "Port", "Protocol", "Event Type", "Timestamp"].map((h) => (
                          <th key={h} className="px-3 py-2.5 text-left">{h}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-(--border) text-(--foreground)">
                      {fetchResult.sample_records.map((r, i) => (
                        <tr key={i} className="hover:bg-(--background-muted)/40">
                          <td className="px-3 py-2 text-emerald-400 font-bold">{r.source_ip}</td>
                          <td className="px-3 py-2">{r.dest_ip}</td>
                          <td className="px-3 py-2 text-(--foreground-muted)">{r.dest_port}</td>
                          <td className="px-3 py-2">
                            <span className="px-1.5 py-0.5 rounded bg-(--background-muted) text-[10px]">{r.protocol}</span>
                          </td>
                          <td className="px-3 py-2">
                            <span className="px-2 py-0.5 rounded-full bg-purple-500/10 border border-purple-500/20 text-purple-400 text-[10px]">
                              {r.event_type}
                            </span>
                          </td>
                          <td className="px-3 py-2 text-(--foreground-muted) text-[11px]">{r.timestamp.slice(0, 19).replace("T", " ")}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}

          {/* Action row */}
          <div className="flex flex-col sm:flex-row items-center gap-3 pt-2 border-t border-(--border)">
            {/* Test connection */}
            <button
              onClick={handleTest}
              disabled={testing || !url.trim()}
              className="px-4 py-2.5 rounded-xl bg-(--background-muted) border border-blue-500/40 hover:border-blue-500 text-blue-400 font-mono font-bold text-xs flex items-center gap-2 transition-all cursor-pointer disabled:opacity-50"
            >
              {testing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Plug className="h-3.5 w-3.5" />}
              {testing ? "Testing…" : "Test Connection"}
            </button>

            {/* Preview mode toggle */}
            <label className="flex items-center gap-1.5 text-xs font-mono text-(--foreground-muted) cursor-pointer">
              <input type="checkbox" checked={previewOnly} onChange={(e) => { setPreviewOnly(e.target.checked); if (e.target.checked) setIngestIntoDb(false); }}
                className="accent-blue-500 cursor-pointer" />
              <Eye className="h-3.5 w-3.5" />
              Preview only (don&apos;t save)
            </label>

            {/* Persist toggle */}
            <label className="flex items-center gap-1.5 text-xs font-mono text-(--foreground-muted) cursor-pointer">
              <input type="checkbox" checked={ingestIntoDb} onChange={(e) => { setIngestIntoDb(e.target.checked); if (e.target.checked) setPreviewOnly(false); }}
                className="accent-emerald-500 cursor-pointer" />
              <Database className="h-3.5 w-3.5" />
              Persist to live DB
            </label>

            <div className="flex-1" />

            {fetchResult && (
              <button onClick={reset} className="px-3 py-2 rounded-xl border border-(--border) text-(--foreground-muted) hover:text-(--foreground) text-xs font-mono cursor-pointer">
                Reset
              </button>
            )}

            {/* Fetch button */}
            <button
              onClick={handleFetch}
              disabled={fetching || !url.trim()}
              className="px-5 py-2.5 rounded-xl bg-blue-600 hover:bg-blue-700 text-white font-bold text-xs flex items-center gap-2 transition-all cursor-pointer disabled:opacity-50 shadow-sm"
            >
              {fetching ? <Loader2 className="h-4 w-4 animate-spin" /> : <Globe className="h-4 w-4" />}
              {fetching ? "Fetching Logs…" : ingestIntoDb ? "Fetch & Ingest" : "Fetch & Preview"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
