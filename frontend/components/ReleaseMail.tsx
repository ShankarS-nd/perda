"use client";

import { useEffect, useMemo, useState } from "react";

const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://172.16.23.15:8000";
const SENDER_KEY = "perda-release-mail-sender";
const NETRADYNE = /^[A-Za-z0-9._%+-]+@netradyne\.com$/i;

interface Highlight { key: string; area: string; before: string; now: string }
interface Check { check: string; result: string; met: boolean; blocks: boolean; waived: boolean }
interface Preview {
  preview_id: string;
  subject: string;
  html: string;
  go: boolean;
  verdict: string;
  checks: Check[];
  analysis_prompt: string;
  failed: string[];
  accepted: string[];
  warnings: string[];
  highlights_source: string;
  generated_at_ist: string;
  sender_name: string;
  tickets: { total: number; open: number };
  platforms: { label: string; pass_pct: number; build_number: number; built_at_ist: string; nightly_runs: number }[];
  thresholds: { approved: boolean };
}
/** Last section of the tab: a ready-to-paste prompt (with the report links) that asks another Claude session to explain each Review item. */
function AnalysisPrompt({ prompt, count }: { prompt: string; count: number }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try { await navigator.clipboard.writeText(prompt); }
    catch { const t = document.getElementById("analysis-prompt") as HTMLTextAreaElement | null; t?.select(); document.execCommand("copy"); }
    setCopied(true); setTimeout(() => setCopied(false), 2000);
  };
  return (
    <section className="space-y-3 rounded-xl border border-white/10 bg-white/[0.03] p-4" aria-label="Analysis prompt">
      <div>
        <h3 className="text-sm font-semibold text-gray-100">Analyse the Review items</h3>
        <p className="mt-1 text-xs text-gray-400">
          {prompt
            ? `Paste this into a Claude session. It asks for the reason behind each of the ${count} Review item${count === 1 ? "" : "s"}, using the report links, and whether to ignore it or take it seriously before release. It is rebuilt with every Preview and sends nothing.`
            : "Every check is met, so there is nothing to analyse for this preview."}
        </p>
      </div>
      {prompt && (
        <>
          <textarea id="analysis-prompt" readOnly value={prompt} rows={16} className="w-full rounded-lg border border-white/10 bg-gray-950 p-3 font-mono text-xs text-gray-200" />
          <button onClick={copy} className={`${BTN} border border-indigo-500/50 text-indigo-200 hover:bg-indigo-500/10`}>{copied ? "Copied" : "Copy prompt"}</button>
        </>
      )}
    </section>
  );
}

interface SendResult { status: "queued" | "failed"; recipients: string[]; detail: string; sent_at_ist: string; verdict: string; subject: string }
interface RunInfo { build_number: number; built_at_ist: string; pass_pct: number; passed: number; executed: number; latest: boolean }
interface Config { platforms: string[]; default_platforms: string[]; max_highlights: number }
interface Sender { email: string; name: string }

/** Preview only: the mail says "light dark" (the reader's client decides), so the browser would follow the system theme and
 *  ignore the toggle. For the preview the chosen scheme replaces that hint. The mail that is sent is not changed. */
function forceScheme(html: string, dark: boolean): string {
  const scheme = dark ? "dark" : "light";
  const stripped = html.replace(/<meta\s+name="(?:supported-)?color-scheme"[^>]*>/gi, "");
  const meta = `<meta name="color-scheme" content="${scheme}"><style>:root{color-scheme:${scheme}}</style>`;
  return /<head[^>]*>/i.test(stripped) ? stripped.replace(/<head[^>]*>/i, (m) => m + meta) : meta + stripped;
}

function Spinner({ className = "h-4 w-4" }: { className?: string }) {
  return (
    <svg className={`${className} animate-spin`} viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <circle cx="12" cy="12" r="9" stroke="currentColor" strokeWidth="3" className="opacity-25" />
      <path d="M21 12a9 9 0 00-9-9" stroke="currentColor" strokeWidth="3" strokeLinecap="round" />
    </svg>
  );
}

/** Seconds since `active` turned true (0 while idle): drives the "still working" timers. */
function useElapsed(active: boolean): number {
  const [sec, setSec] = useState(0);
  useEffect(() => {
    if (!active) { setSec(0); return; }
    const t0 = Date.now();
    const id = setInterval(() => setSec(Math.floor((Date.now() - t0) / 1000)), 1000);
    return () => clearInterval(id);
  }, [active]);
  return sec;
}

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, { cache: "no-store", ...init });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${res.status})`);
  return body as T;
}

const post = (path: string, data: unknown) =>
  ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }) as RequestInit;

const INPUT = "w-full rounded-lg border border-white/10 bg-white/[0.03] px-3 py-1.5 text-sm text-gray-200 placeholder:text-gray-600 focus:outline-none focus:border-indigo-500/50";
const BTN = "rounded-lg px-4 py-2 text-sm font-medium disabled:cursor-not-allowed disabled:opacity-40";

function parseRecipients(text: string): { good: string[]; bad: string[] } {
  const seen = new Set<string>();
  const good: string[] = [];
  const bad: string[] = [];
  for (const raw of text.split(/[\s,;]+/)) {
    const a = raw.trim();
    if (!a || seen.has(a.toLowerCase())) continue;
    seen.add(a.toLowerCase());
    (NETRADYNE.test(a) ? good : bad).push(a);
  }
  return { good, bad };
}

export default function ReleaseMail() {
  const [config, setConfig] = useState<Config | null>(null);
  const [sender, setSender] = useState<Sender | null>(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    api<Config>("/release-mail/config").then(setConfig).catch(() => setConfig(null));
    try {
      const saved = JSON.parse(localStorage.getItem(SENDER_KEY) ?? "null");
      if (saved?.email && NETRADYNE.test(saved.email) && saved?.name) {
        setSender(saved);
        // a remembered sender is checked again, so an address saved before the check existed does not stay
        api(`/release-mail/sender?email=${encodeURIComponent(saved.email)}`).catch((e: Error) => {
          if (!/did not answer/.test(e.message)) { setSender(null); try { localStorage.removeItem(SENDER_KEY); } catch { /* no storage */ } }
        });
      }
    } catch { /* no storage */ }
    setReady(true);
  }, []);

  const saveSender = (s: Sender | null) => {
    setSender(s);
    try { s ? localStorage.setItem(SENDER_KEY, JSON.stringify(s)) : localStorage.removeItem(SENDER_KEY); } catch { /* no storage */ }
  };

  if (!ready) return null;
  if (!sender) return <SenderGate onDone={saveSender} />;
  return <Composer sender={sender} config={config} onChangeSender={() => saveSender(null)} onRename={(name) => saveSender({ ...sender, name })} />;
}

/* ---------------------------------------------------------------- step 0: who is sending */
function SenderGate({ onDone }: { onDone: (s: Sender) => void }) {
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [checked, setChecked] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const check = async () => {
    setBusy(true); setError("");
    try {
      const r = await api<Sender>(`/release-mail/sender?email=${encodeURIComponent(email.trim())}`);
      setEmail(r.email); setName(r.name); setChecked(true);
    } catch (e) { setError((e as Error).message); }
    setBusy(false);
  };

  return (
    <div className="mx-auto max-w-xl space-y-4 rounded-xl border border-indigo-500/40 bg-indigo-500/[0.04] p-6 ring-1 ring-indigo-500/20">
      <div>
        <h2 className="text-base font-semibold text-gray-100">Who is sending this mail?</h2>
        <p className="mt-1 text-sm text-gray-400">
          Enter your @netradyne.com address to continue. It is used for “Send to me first”, and your name goes on the mail’s sign-off.
        </p>
      </div>
      <label className="block text-xs font-medium text-gray-400">
        Your @netradyne.com address
        <input
          autoFocus
          value={email}
          onChange={(e) => { setEmail(e.target.value); setChecked(false); setError(""); }}
          onKeyDown={(e) => { if (e.key === "Enter" && !checked && email.trim()) check(); }}
          placeholder="first.last@netradyne.com"
          className={`${INPUT} mt-1 border-indigo-500/60`}
        />
      </label>
      {checked && (
        <label className="block text-xs font-medium text-gray-400">
          Name for the sign-off (taken from your address: check it, edit if wrong)
          <input value={name} onChange={(e) => setName(e.target.value)} className={`${INPUT} mt-1`} />
        </label>
      )}
      {error && <p className="text-sm text-red-300">{error}</p>}
      {!checked ? (
        <button onClick={check} disabled={busy || !email.trim()} className={`${BTN} bg-indigo-500 text-white hover:bg-indigo-400`}>
          {busy ? "Checking" : "Continue"}
        </button>
      ) : (
        <button onClick={() => onDone({ email: email.trim(), name: name.trim() })} disabled={!name.trim()} className={`${BTN} bg-indigo-500 text-white hover:bg-indigo-400`}>
          Use this name and continue
        </button>
      )}
    </div>
  );
}

/* ---------------------------------------------------------------- the tab */
function Composer({ sender, config, onChangeSender, onRename }: { sender: Sender; config: Config | null; onChangeSender: () => void; onRename: (n: string) => void }) {
  const [release, setRelease] = useState("");
  const [rc, setRc] = useState("");
  const [platforms, setPlatforms] = useState<string[]>([]);
  const [recipText, setRecipText] = useState("");
  const [highlights, setHighlights] = useState<Highlight[]>([]);
  const [editName, setEditName] = useState(false);

  // Which nightly build of the RC the mail shows, per platform. The other runs of the RC stay in as the multiple-runs check.
  const [runsBy, setRunsBy] = useState<Record<string, RunInfo[]> | null>(null);
  const [picks, setPicks] = useState<Record<string, number>>({});
  const [loadingBuilds, setLoadingBuilds] = useState(false);
  const [buildsError, setBuildsError] = useState("");

  const [preview, setPreview] = useState<Preview | null>(null);
  const [previewKey, setPreviewKey] = useState("");
  const [building, setBuilding] = useState(false);
  const buildSec = useElapsed(building);
  const [previewDark, setPreviewDark] = useState(true); // the page is dark, so the mail preview starts dark; the toggle flips it
  const [error, setError] = useState("");
  const [drafting, setDrafting] = useState(false);
  const draftSec = useElapsed(drafting);
  const [draftNote, setDraftNote] = useState<{ unclear: string[]; considered: number } | null>(null);
  const [kept, setKept] = useState(false);   // "No, keep Needs review" answered; lives only for the current preview

  const [confirmTo, setConfirmTo] = useState<string[] | null>(null);
  const [ack, setAck] = useState(false);
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState<SendResult | null>(null);
  const [sendError, setSendError] = useState("");

  useEffect(() => { if (config && platforms.length === 0) setPlatforms(config.default_platforms); }, [config]); // eslint-disable-line react-hooks/exhaustive-deps

  const inputsOk = /^\d+\.\d+$/.test(release.trim()) && /^rc\.\d+$/i.test(rc.trim()) && platforms.length > 0;
  const platformsKey = [...platforms].sort().join("|");

  useEffect(() => {
    if (!inputsOk) { setRunsBy(null); setBuildsError(""); setLoadingBuilds(false); return; }
    let dead = false;
    setLoadingBuilds(true); setBuildsError("");
    const t = setTimeout(() => {
      api<{ platforms: Record<string, RunInfo[]> }>("/release-mail/builds", post("/release-mail/builds", { release: release.trim(), rc: rc.trim().toLowerCase(), platforms }))
        .then((r) => {
          if (dead) return;
          setRunsBy(r.platforms);
          // the latest run is preselected; an earlier pick is kept while it is still on offer
          setPicks((cur) => {
            const next: Record<string, number> = {};
            for (const [label, list] of Object.entries(r.platforms)) {
              if (list.length) next[label] = list.some((x) => x.build_number === cur[label]) ? cur[label] : list[0].build_number;
            }
            return next;
          });
        })
        .catch((e: Error) => { if (!dead) { setRunsBy(null); setBuildsError(e.message); } })
        .finally(() => { if (!dead) setLoadingBuilds(false); });
    }, 500);
    return () => { dead = true; clearTimeout(t); };
  }, [release, rc, platformsKey, inputsOk]); // eslint-disable-line react-hooks/exhaustive-deps

  const activePicks: Record<string, number> = Object.fromEntries(platforms.filter((p) => picks[p] !== undefined).map((p) => [p, picks[p]]));
  const inputsKey = JSON.stringify([release.trim(), rc.trim().toLowerCase(), [...platforms].sort(), Object.entries(activePicks).sort(), highlights, sender.email, sender.name]);
  const stale = !!preview && previewKey !== inputsKey;
  const { good, bad } = useMemo(() => parseRecipients(recipText), [recipText]);

  // A waiver exists only inside the preview it was requested for: a plain Preview always sends none.
  const build = async (waive: string[] = []) => {
    setBuilding(true); setError(""); setResult(null); setSendError(""); setKept(false);
    try {
      const p = await api<Preview>("/release-mail/preview", post("/release-mail/preview", {
        release, rc, platforms, sender_email: sender.email, sender_name: sender.name, highlights, waive_checks: waive, builds: activePicks,
      }));
      setPreview(p); setPreviewKey(inputsKey);
    } catch (e) { setError((e as Error).message); if (waive.length === 0) setPreview(null); }
    setBuilding(false);
  };

  // Claude drafts Before/Now; the rows land in the editable list below and only enter the mail when you press Preview.
  const draft = async () => {
    setDrafting(true); setError(""); setDraftNote(null);
    try {
      const d = await api<{ highlights: Highlight[]; unclear: string[]; considered: number }>("/release-mail/draft-highlights", post("/release-mail/draft-highlights", { release, rc }));
      setHighlights(d.highlights); setDraftNote({ unclear: d.unclear, considered: d.considered });
    } catch (e) { setError((e as Error).message); }
    setDrafting(false);
  };

  const openConfirm = (to: string[]) => { setAck(false); setSendError(""); setConfirmTo(to); };

  const send = async () => {
    if (!preview || !confirmTo) return;
    setSending(true); setSendError("");
    try {
      const r = await api<SendResult>("/release-mail/send", post("/release-mail/send", {
        preview_id: preview.preview_id, recipients: confirmTo, confirm: true, acknowledge_review: ack,
      }));
      setResult(r); setConfirmTo(null);
    } catch (e) { setSendError((e as Error).message); }
    setSending(false);
  };

  const canPreview = !building && inputsOk && !loadingBuilds && !!runsBy && Object.keys(activePicks).length > 0;
  const canSend = !!preview && !stale && !sending;

  return (
    <div className="space-y-5">
      {/* sender bar */}
      <div className="flex flex-wrap items-center gap-3 rounded-xl border border-white/[0.06] bg-white/[0.02] px-4 py-2.5 text-sm">
        <span className="text-gray-400">Sender</span>
        <span className="font-medium text-gray-200">{sender.email}</span>
        <span className="text-gray-600">·</span>
        <span className="text-gray-400">Signs off as</span>
        {editName ? (
          <input autoFocus value={sender.name} onChange={(e) => onRename(e.target.value)} onBlur={() => sender.name.trim() && setEditName(false)} className={`${INPUT} w-48`} />
        ) : (
          <button onClick={() => setEditName(true)} className="font-medium text-gray-200 underline decoration-dotted underline-offset-4 hover:text-white" title="Edit the sign-off name">{sender.name}</button>
        )}
        <button onClick={onChangeSender} className="ml-auto text-xs text-gray-400 hover:text-gray-200">Change sender</button>
      </div>

      {/* inputs */}
      <div className="grid gap-4 rounded-xl border border-white/[0.06] bg-white/[0.02] p-4 lg:grid-cols-[auto_auto_1fr]">
        <label className="text-xs font-medium text-gray-400">Release
          <input value={release} onChange={(e) => setRelease(e.target.value)} placeholder="6.17" className={`${INPUT} mt-1 w-28`} />
        </label>
        <label className="text-xs font-medium text-gray-400">RC
          <input value={rc} onChange={(e) => setRc(e.target.value)} placeholder="rc.3" className={`${INPUT} mt-1 w-28`} />
        </label>
        <fieldset>
          <legend className="text-xs font-medium text-gray-400">Platforms</legend>
          <div className="mt-1 flex flex-wrap gap-2">
            {(config?.platforms ?? []).map((p) => (
              <label key={p} className={`cursor-pointer rounded-lg border px-3 py-1.5 text-sm ${platforms.includes(p) ? "border-indigo-500/50 bg-indigo-500/10 text-indigo-200" : "border-white/10 text-gray-400"}`}>
                <input type="checkbox" className="mr-2" checked={platforms.includes(p)} onChange={() => setPlatforms((cur) => (cur.includes(p) ? cur.filter((x) => x !== p) : [...cur, p]))} />
                {p}
              </label>
            ))}
            {!config && <span className="text-xs text-gray-500">Loading platforms</span>}
          </div>
        </fieldset>

        {inputsOk && (
          <div className="rounded-lg border border-white/10 bg-white/[0.02] p-3 lg:col-span-3">
            <div className="flex items-center gap-2 text-xs font-medium text-gray-300">
              Which build should the mail show?
              {loadingBuilds && <span className="inline-flex items-center gap-1.5 text-gray-500"><Spinner className="h-3.5 w-3.5" />Looking up the runs…</span>}
            </div>
            <p className="mt-0.5 text-xs text-gray-500">
              The pass rate, the comparisons and the checks use the build you pick for each platform. The other {rc.trim() || "RC"} runs shown stay in as the multiple-runs check (stability).
            </p>
            {buildsError && <p className="mt-2 text-sm text-red-300">{buildsError}</p>}
            {runsBy && Object.keys(activePicks).length === 0 && !loadingBuilds && (
              <p className="mt-2 text-sm text-amber-200">No {rc.trim()} runs found for {release.trim()} on the chosen platforms. Check the RC, or pick other platforms.</p>
            )}
            {runsBy && (
              <div className="mt-2 grid gap-3 sm:grid-cols-2">
                {(config?.platforms ?? []).filter((l) => platforms.includes(l)).map((label) => {
                  const list = runsBy[label] ?? [];
                  return (
                    <fieldset key={label} className="rounded-lg border border-white/[0.08] p-2.5">
                      <legend className="px-1 text-xs font-semibold text-indigo-200">{label}</legend>
                      {list.length === 0 && <p className="text-xs text-gray-500">No {rc.trim()} runs yet: this platform will be left out.</p>}
                      {list.map((r) => (
                        <label key={r.build_number} className={`flex cursor-pointer items-center gap-2 rounded-md px-2 py-1 text-xs ${picks[label] === r.build_number ? "bg-indigo-500/10 text-indigo-100" : "text-gray-400 hover:bg-white/[0.04]"}`}>
                          <input type="radio" name={`pick-${label}`} checked={picks[label] === r.build_number} onChange={() => setPicks((c) => ({ ...c, [label]: r.build_number }))} />
                          <span className="font-medium">#{r.build_number}</span>
                          <span>{r.built_at_ist || "time unknown"}</span>
                          <span className="ml-auto tabular-nums">{r.pass_pct.toFixed(1)}% ({r.passed.toLocaleString()} / {r.executed.toLocaleString()})</span>
                          {r.latest && <span className="rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-300">latest</span>}
                        </label>
                      ))}
                      {list.length === 1 && <p className="mt-1 px-2 text-[11px] text-gray-500">Only one run so far, so the stability check shows n/a.</p>}
                    </fieldset>
                  );
                })}
              </div>
            )}
          </div>
        )}

        <div className="lg:col-span-3">
          <label className="text-xs font-medium text-gray-400">Recipients: only @netradyne.com addresses, separated by commas, spaces or new lines
            <textarea value={recipText} onChange={(e) => setRecipText(e.target.value)} rows={2} placeholder="name@netradyne.com, other@netradyne.com" className={`${INPUT} mt-1`} />
          </label>
          {bad.length > 0 && <p className="mt-1 text-xs text-red-300">Not accepted (must be @netradyne.com): {bad.join(", ")}</p>}
          {good.length > 0 && <p className="mt-1 text-xs text-gray-500">{good.length} recipient{good.length > 1 ? "s" : ""}. Nobody else is added.</p>}
        </div>

        <div className="lg:col-span-3">
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-gray-400">Highlights (optional). Leave empty to use the saved list or the ticket list.</span>
            <button onClick={draft} disabled={drafting || !/^\d+\.\d+$/.test(release.trim()) || !/^rc\.\d+$/i.test(rc.trim())} className="ml-auto mr-4 text-xs text-emerald-300 hover:text-emerald-200 disabled:opacity-40">{drafting ? <span className="inline-flex items-center gap-1.5"><Spinner className="h-3.5 w-3.5" />Drafting with Claude… {draftSec} s</span> : "✨ Draft with Claude"}</button>
            <button
              onClick={() => setHighlights((h) => [...h, { key: "", area: "", before: "", now: "" }])}
              disabled={highlights.length >= (config?.max_highlights ?? 15)}
              className="text-xs text-indigo-300 hover:text-indigo-200 disabled:opacity-40"
            >+ Add highlight</button>
          </div>
          {draftNote && (
            <p className="mt-2 rounded-lg border border-emerald-500/30 bg-emerald-500/5 px-3 py-2 text-xs text-emerald-200">
              Drafted by Claude from {draftNote.considered} feature tickets and their pull-request titles. Check every row and edit it: Claude only knows what the tickets say.
              {draftNote.unclear.length > 0 && <> “Not described in the ticket” in Before ({draftNote.unclear.join(", ")}): write the old behaviour or leave as is. Nothing goes into the mail until you press Preview.</>}
            </p>
          )}
          {highlights.map((h, i) => (
            <div key={i} className="mt-2 grid gap-2 sm:grid-cols-[110px_1fr_1.5fr_1.5fr_auto]">
              {(["key", "area", "before", "now"] as const).map((f) => (
                <input key={f} value={h[f]} placeholder={f === "key" ? "DT-1234" : f === "area" ? "Area" : f === "before" ? "Before (plain words)" : "Now (plain words)"} aria-label={f}
                  onChange={(e) => setHighlights((cur) => cur.map((x, j) => (j === i ? { ...x, [f]: e.target.value } : x)))} className={INPUT} />
              ))}
              <button onClick={() => setHighlights((cur) => cur.filter((_, j) => j !== i))} className="px-2 text-gray-500 hover:text-red-300" aria-label="Remove highlight">✕</button>
            </div>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-3 lg:col-span-3">
          <button onClick={() => build()} disabled={!canPreview} className={`${BTN} bg-indigo-500 text-white hover:bg-indigo-400`}>{building ? <span className="inline-flex items-center gap-2"><Spinner />Building the mail…</span> : "Preview"}</button>
          {building && <span className="text-xs text-gray-500">{buildSec} s</span>}
        </div>
        {building && (
          <div role="status" aria-live="polite" className="flex items-start gap-3 rounded-lg border border-indigo-500/30 bg-indigo-500/[0.06] px-4 py-3 lg:col-span-3">
            <Spinner className="mt-0.5 h-5 w-5 shrink-0 text-indigo-300" />
            <div className="text-sm text-gray-300">
              <div className="font-medium text-indigo-200">Building the mail… {buildSec} s</div>
              <div className="mt-0.5 text-xs text-gray-400">
                {buildSec < 20
                  ? "Reading the nightly runs and tickets."
                  : "Comparing with the previous RC and release. Reports are fetched one at a time, so a new release can take a minute or two. It is still working."}
              </div>
            </div>
          </div>
        )}
        {error && <p className="text-sm text-red-300 lg:col-span-3">{error}</p>}
      </div>

      {/* preview */}
      {preview && (
        <div className="space-y-4">
          {stale && <p className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-200">You changed an input after this preview. Press Preview again before sending.</p>}

          <div className="flex flex-wrap items-center gap-3 rounded-xl border border-white/[0.06] bg-white/[0.02] p-4">
            <span className={`rounded-full px-3 py-1 text-sm font-semibold ${preview.go ? "bg-emerald-500/15 text-emerald-300" : "bg-amber-500/15 text-amber-300"}`}>{preview.verdict}</span>
            <div className="min-w-0 flex-1">
              <div className="text-xs text-gray-500">Subject</div>
              <div className="break-words text-sm text-gray-200">{preview.subject}</div>
            </div>
            <div className="text-xs text-gray-500">Built {preview.generated_at_ist}</div>
          </div>

          {!preview.go && preview.failed.length > 0 && !stale && (
            <div className="space-y-3 rounded-xl border border-amber-500/50 bg-amber-500/[0.07] p-4">
              <h3 className="text-base font-semibold text-amber-200">Needs your review</h3>
              <ul className="space-y-1 text-sm text-gray-200">
                {preview.checks.filter((c) => c.blocks && !c.met).map((c) => (
                  <li key={c.check}><span className="font-medium">{c.check}</span><span className="text-gray-400">: {c.result}</span></li>
                ))}
              </ul>
              {kept ? (
                <p className="text-sm text-gray-400">Kept as Needs review. Press Preview again to ask this question afresh.</p>
              ) : (
                <div className="space-y-2">
                  <p className="text-sm text-gray-200">Can we ignore these items and treat the release as Go-Ahead?</p>
                  <div className="flex flex-wrap gap-3">
                    <button onClick={() => setKept(true)} disabled={building} className={`${BTN} border border-white/10 text-gray-200 hover:bg-white/[0.05]`}>No, keep Needs review</button>
                    <button onClick={() => build(preview.failed)} disabled={building} className={`${BTN} bg-amber-500 text-gray-950 hover:bg-amber-400`}>{building ? <span className="inline-flex items-center gap-2"><Spinner className="h-3.5 w-3.5" />Rebuilding… {buildSec} s</span> : "Yes, ignore these and show Go-Ahead"}</button>
                  </div>
                  <p className="text-xs text-gray-500">The mail will still list them as “Accepted” with your name. This applies to this preview only.</p>
                </div>
              )}
            </div>
          )}
          {preview.accepted.length > 0 && (
            <p className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-200">
              Go-Ahead with {preview.accepted.length} accepted review item{preview.accepted.length === 1 ? "" : "s"}: {preview.accepted.join("; ")}. The mail lists them as Accepted. Press Preview to go back to the real verdict.
            </p>
          )}
          {preview.warnings.map((w) => <p key={w} className="rounded-lg border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-sm text-amber-200">{w}</p>)}
          {!preview.thresholds.approved && <p className="text-xs text-gray-500">The sign-off limits (90%, 3-pt margin, 95%, 98%) are proposed and not yet approved; the mail says so.</p>}
          <p className="text-xs text-gray-500">
            Based on {preview.platforms.map((p) => `${p.label} build #${p.build_number} (${p.built_at_ist || "time unknown"}, ${p.nightly_runs} nightly run${p.nightly_runs > 1 ? "s" : ""})`).join(" · ")}.
            Highlights: {preview.highlights_source}.
          </p>

          <div className="overflow-x-auto rounded-xl border border-white/[0.06]">
            <table className="w-full text-sm">
              <thead><tr className="border-b border-white/[0.06] text-left text-xs uppercase text-gray-500">
                <th className="px-4 py-3 font-medium">Sign-off check</th><th className="px-4 py-3 font-medium">Result</th><th className="px-4 py-3 font-medium">Met?</th>
              </tr></thead>
              <tbody>
                {preview.checks.map((c) => (
                  <tr key={c.check} className="border-b border-white/[0.04] last:border-0">
                    <td className="px-4 py-2.5 text-gray-200">{c.check}</td>
                    <td className="px-4 py-2.5 text-gray-400">{c.result}</td>
                    <td className="px-4 py-2.5"><span className={`rounded-full px-2 py-0.5 text-xs font-semibold ${c.waived ? "border border-amber-400 bg-amber-100/10 text-amber-200" : c.met ? "bg-emerald-500/15 text-emerald-300" : "bg-amber-500/15 text-amber-300"}`}>{c.met ? "Yes" : c.waived ? "Accepted" : "Review"}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <span className="text-xs font-medium text-gray-400">Preview as</span>
            <div role="group" aria-label="Preview mode" className="inline-flex overflow-hidden rounded-lg border border-white/10 text-xs">
              {([["Dark", true], ["Light", false]] as const).map(([label, dark]) => (
                <button key={label} onClick={() => setPreviewDark(dark)} aria-pressed={previewDark === dark}
                  className={`px-3 py-1.5 ${previewDark === dark ? "bg-indigo-500/20 text-indigo-200" : "text-gray-400 hover:bg-white/[0.05]"}`}>{label}</button>
              ))}
            </div>
            <span className="text-xs text-gray-500">A browser-style preview. Outlook and Gmail may draw dark mode a little differently.</span>
          </div>
          <iframe title="Mail preview" srcDoc={forceScheme(preview.html, previewDark)} sandbox="" className="h-[720px] w-full rounded-xl border border-white/[0.06]" style={{ colorScheme: previewDark ? "dark" : "light", backgroundColor: previewDark ? "#0e1015" : "#ffffff" }} />

          <div className="flex flex-wrap items-center gap-3">
            <button onClick={() => openConfirm([sender.email])} disabled={!canSend} className={`${BTN} border border-indigo-500/50 text-indigo-200 hover:bg-indigo-500/10`}>Send to me first</button>
            <button onClick={() => openConfirm(good)} disabled={!canSend || good.length === 0 || bad.length > 0} className={`${BTN} bg-indigo-500 text-white hover:bg-indigo-400`}>
              Send to {good.length || "the"} recipient{good.length === 1 ? "" : "s"}
            </button>
            {good.length === 0 && <span className="text-xs text-gray-500">Enter recipients above to send to others.</span>}
            {bad.length > 0 && <span className="text-xs text-red-300">Fix the recipient list first.</span>}
          </div>

          {result && (
            <div className={`rounded-xl border p-4 text-sm ${result.status === "queued" ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-200" : "border-red-500/40 bg-red-500/10 text-red-200"}`}>
              <div className="font-semibold">{result.status === "queued" ? "Queued" : "Failed"} · {result.sent_at_ist}</div>
              <div className="mt-1">{result.detail}</div>
              <div className="mt-1 break-words">{result.status === "queued" ? "Addressed to" : "Not sent to"}: {result.recipients.join(", ")}</div>
            </div>
          )}

          <AnalysisPrompt prompt={preview.analysis_prompt} count={preview.failed.length} />
        </div>
      )}

      {/* confirm step */}
      {confirmTo && preview && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4" role="dialog" aria-modal="true" aria-label="Confirm send">
          <div className="w-full max-w-lg space-y-4 rounded-xl border border-white/10 bg-gray-900 p-5">
            <h3 className="text-base font-semibold text-gray-100">Send this mail?</h3>
            <div className="text-sm text-gray-300">
              <div className="text-xs text-gray-500">Subject</div>{preview.subject}
            </div>
            <div className="text-sm text-gray-300">
              <div className="text-xs text-gray-500">It will be sent to exactly these {confirmTo.length} address{confirmTo.length === 1 ? "" : "es"} and nobody else</div>
              <ul className="mt-1 max-h-40 overflow-auto rounded-lg border border-white/10 bg-white/[0.03] p-2 font-mono text-xs">
                {confirmTo.map((a) => <li key={a}>{a}</li>)}
              </ul>
            </div>
            {preview.accepted.length > 0 && (
              <div className="rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 text-sm text-amber-200">
                <b>Go-Ahead with {preview.accepted.length} accepted review item{preview.accepted.length === 1 ? "" : "s"}:</b>
                <ul className="mt-1 list-disc pl-5">{preview.accepted.map((a) => <li key={a}>{a}</li>)}</ul>
              </div>
            )}
            {!preview.go && (
              <label className="flex gap-2 rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 text-sm text-amber-200">
                <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} className="mt-1" />
                <span><b>This mail says “Needs review”, not Go-Ahead.</b> Tick to confirm you want to send it anyway.</span>
              </label>
            )}
            {sendError && <p className="text-sm text-red-300">{sendError}</p>}
            <div className="flex justify-end gap-3">
              <button onClick={() => setConfirmTo(null)} disabled={sending} className={`${BTN} border border-white/10 text-gray-300 hover:bg-white/[0.05]`}>Cancel</button>
              <button onClick={send} disabled={sending || (!preview.go && !ack)} className={`${BTN} bg-indigo-500 text-white hover:bg-indigo-400`}>{sending ? <span className="inline-flex items-center gap-2"><Spinner className="h-3.5 w-3.5" />Sending…</span> : "Confirm and send"}</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
