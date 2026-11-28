import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Network,
  Sprout,
  List,
  Map as MapIcon,
  Sun,
  Moon,
  ArrowUp,
  Sparkles,
  MapPin,
  Users,
  ChevronUp,
  ChevronDown,
  Droplets,
  Clock,
  Check,
  Search,
  Navigation,
  X,
} from "lucide-react";

/* ───────────────────────────── Data & helpers ───────────────────────────── */

const DAY = 86400000;
const daysAgo = (n) => new Date(Date.now() - n * DAY).toISOString();

const SEED = [
  { id: 1, name: "Tara", role: "Owner", location: "Oceanside Gym", context: "Owner at Oceanside Gym", lastMet: daysAgo(3), interactions: 1, circle: "network", notes: ["Met Tara, owner of Oceanside Gym, during a morning class."] },
  { id: 2, name: "John", role: "Owner", location: "Oceanside Gym", context: "Owner at Oceanside Gym", lastMet: daysAgo(3), interactions: 1, circle: "network", notes: ["John co-owns Oceanside Gym with Tara. Into trail running."] },
  { id: 3, name: "Maya", role: "Sister", location: "Encinitas Farmers Market", context: "Sister · Sunday market ritual", lastMet: daysAgo(5), interactions: 64, circle: "family", notes: ["Sunday market run. Her birthday is coming up on the 18th."] },
  { id: 4, name: "Devin", role: "Best friend", location: "Carlsbad Coffee Shop", context: "College roommate · Weekly coffee", lastMet: daysAgo(9), interactions: 31, circle: "close", notes: ["Weekly coffee. Thinking about leaving his job to start a studio."] },
  { id: 5, name: "Priya", role: "Product Lead", location: "Carlsbad Coffee Shop", context: "Devin's friend · Product Lead at Northwind", lastMet: daysAgo(21), interactions: 7, circle: "network", notes: ["Devin introduced us. She just got into bouldering and lent me her favorite book on craft."] },
];

const STAGES = [
  { min: 0, next: 3, emoji: "🌱", label: "Seedling" },
  { min: 3, next: 10, emoji: "🌿", label: "Sprouting" },
  { min: 10, next: 25, emoji: "🪴", label: "Rooted" },
  { min: 25, next: null, emoji: "🌳", label: "Mature" },
];

function stageFor(c) {
  if (c.circle === "family" && c.interactions >= 25) return { min: 25, next: null, emoji: "🌸", label: "In Bloom" };
  return [...STAGES].reverse().find((s) => c.interactions >= s.min);
}

function relTime(iso) {
  const d = Math.floor((Date.now() - new Date(iso).getTime()) / DAY);
  if (d <= 0) return "Today";
  if (d === 1) return "Yesterday";
  if (d < 7) return "Recently";
  if (d < 30) return `${Math.round(d / 7)}w ago`;
  return `${Math.round(d / 30)}mo ago`;
}

const initials = (name) => name.split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);

// Lightweight "NLP": pulls a name, a place ("at X") and a role from free text.
const STOP = new Set(
  "I I'm Met Meet Meeting Today Yesterday Tonight This Morning Afternoon Evening The A An Had Ran Saw Caught Grabbed Bumped Just Talked Chatted Coffee Lunch Dinner Drinks Breakfast With And At On In Into Spoke Called Texted Monday Tuesday Wednesday Thursday Friday Saturday Sunday New Quick Great Finally Got Introduced Went Hung Played We She He They Her His Their"
    .split(" ")
);
const ROLES = ["co-owner", "owner", "founder", "manager", "coach", "trainer", "barista", "investor", "designer", "engineer", "doctor", "neighbor", "colleague", "director", "ceo", "cto", "recruiter", "teacher", "realtor", "chef", "friend", "mentor"];

function parseEntry(text) {
  const locMatch = text.match(/\b(?:at|@)\s+(?:the\s+)?([A-Z][\w'&-]*(?:\s+[A-Z][\w'&-]*)*)/);
  const location = locMatch ? locMatch[1].trim() : null;
  const locWords = new Set(location ? location.split(/\s+/) : []);
  const words = (text.match(/\b[A-Z][a-z'’-]+\b/g) || []).map((w) => w.replace(/['’]s$/, ""));
  const name = words.find((w) => !STOP.has(w) && !locWords.has(w)) || null;
  const roleMatch = text.match(new RegExp(`\\b(${ROLES.join("|")})\\b`, "i"));
  const role = roleMatch ? cap(roleMatch[1].toLowerCase()) : null;
  const context = role && location ? `${role} at ${location}` : role || (location ? `Met at ${location}` : text.slice(0, 56));
  return { name, location, role, context };
}

/* ───────────────────────────── Theme ───────────────────────────── */

const THEMES = {
  dark: {
    text: "text-rose-50",
    muted: "text-rose-100/60",
    faint: "text-rose-100/35",
    glass: "bg-white/[0.05] border border-white/10 backdrop-blur-2xl shadow-[0_10px_50px_-20px_rgba(0,0,0,0.8)]",
    glassStrong: "bg-white/[0.08] border border-white/15 backdrop-blur-2xl shadow-[0_20px_60px_-20px_rgba(0,0,0,0.9)]",
    hover: "hover:bg-white/[0.06]",
    divider: "border-white/[0.07]",
    chip: "bg-white/[0.06] border border-white/10 text-rose-100/75",
    accent: "text-[#ff7a9c]",
    tabActive: "bg-white/[0.12] text-white shadow-[inset_0_1px_0_rgba(255,255,255,0.12)]",
    tabIdle: "text-rose-100/50 hover:text-rose-50 hover:bg-white/[0.05]",
    placeholder: "placeholder:text-rose-100/35",
    track: "bg-white/10",
    line: "rgba(255,190,205,0.18)",
    lineHot: "rgba(255,110,145,0.95)",
    grid: "rgba(255,255,255,0.045)",
    gridMajor: "rgba(255,255,255,0.08)",
    ocean: "rgba(120,30,60,0.35)",
    road: "rgba(255,200,215,0.12)",
  },
  light: {
    text: "text-[#2b0a14]",
    muted: "text-[#4a1526]/65",
    faint: "text-[#4a1526]/40",
    glass: "bg-white/45 border border-white/70 backdrop-blur-2xl shadow-[0_10px_40px_-18px_rgba(138,28,56,0.35)]",
    glassStrong: "bg-white/70 border border-white/80 backdrop-blur-2xl shadow-[0_20px_50px_-20px_rgba(138,28,56,0.45)]",
    hover: "hover:bg-white/50",
    divider: "border-[#8a1c38]/10",
    chip: "bg-white/60 border border-white/80 text-[#5a1a2c]/80",
    accent: "text-[#b3214a]",
    tabActive: "bg-white/85 text-[#8a1c38] shadow-sm",
    tabIdle: "text-[#5a1a2c]/55 hover:text-[#8a1c38] hover:bg-white/40",
    placeholder: "placeholder:text-[#5a1a2c]/40",
    track: "bg-[#8a1c38]/10",
    line: "rgba(138,28,56,0.22)",
    lineHot: "rgba(194,36,79,0.95)",
    grid: "rgba(138,28,56,0.06)",
    gridMajor: "rgba(138,28,56,0.11)",
    ocean: "rgba(255,200,215,0.45)",
    road: "rgba(138,28,56,0.12)",
  },
};

const ACCENT_GRAD = "bg-gradient-to-br from-[#ff5c87] via-[#d6285a] to-[#8a1c38]";

const TABS = [
  { id: "network", label: "Network", icon: Network, title: "Neural Web", sub: "How your people and places interconnect." },
  { id: "garden", label: "Garden", icon: Sprout, title: "Living Garden", sub: "Every relationship grows with attention." },
  { id: "ledger", label: "Ledger", icon: List, title: "Ledger", sub: "Everyone you hold in mind, at a glance." },
  { id: "atlas", label: "Atlas", icon: MapIcon, title: "Atlas", sub: "The places where your moments happen." },
];

/* ───────────────────────────── Tab 1: Neural Web ───────────────────────────── */

function layoutGraph(contacts) {
  const clamp = (v) => Math.max(7, Math.min(93, v));
  const nodes = [{ id: "me", type: "me", label: "You", x: 50, y: 50 }];
  const edges = [];
  const locs = [...new Set(contacts.map((c) => c.location).filter(Boolean))];
  const n = Math.max(locs.length, 1);

  locs.forEach((loc, i) => {
    const a = -Math.PI / 2 + 0.5 + (i * 2 * Math.PI) / n;
    const hx = 50 + 22 * Math.cos(a);
    const hy = 50 + 24 * Math.sin(a);
    const hubId = `loc-${loc}`;
    nodes.push({ id: hubId, type: "hub", label: loc, x: clamp(hx), y: clamp(hy) });
    edges.push({ from: "me", to: hubId });

    const people = contacts.filter((c) => c.location === loc);
    const spread = Math.min(1.9, 0.75 * (people.length - 1));
    people.forEach((c, k) => {
      const ca = people.length === 1 ? a : a - spread / 2 + (k * spread) / (people.length - 1);
      nodes.push({ id: `c-${c.id}`, type: "person", contact: c, label: c.name, x: clamp(hx + 18 * Math.cos(ca)), y: clamp(hy + 18 * Math.sin(ca)) });
      edges.push({ from: hubId, to: `c-${c.id}` });
    });
  });

  const loose = contacts.filter((c) => !c.location);
  loose.forEach((c, k) => {
    const a = Math.PI / 2 + 0.3 + (k * 2 * Math.PI) / Math.max(loose.length, 1) / 3;
    nodes.push({ id: `c-${c.id}`, type: "person", contact: c, label: c.name, x: clamp(50 + 14 * Math.cos(a)), y: clamp(50 + 18 * Math.sin(a)) });
    edges.push({ from: "me", to: `c-${c.id}` });
  });

  return { nodes, edges };
}

function NetworkView({ contacts, t, freshId, onForget }) {
  const { nodes, edges } = useMemo(() => layoutGraph(contacts), [contacts]);
  const [hover, setHover] = useState(null);
  const [selected, setSelected] = useState(null);
  const active = hover || selected;
  const byId = useMemo(() => Object.fromEntries(nodes.map((n) => [n.id, n])), [nodes]);

  const lit = useMemo(() => {
    if (!active) return null;
    const s = new Set([active]);
    edges.forEach((e) => {
      if (e.from === active) s.add(e.to);
      if (e.to === active) s.add(e.from);
    });
    return s;
  }, [active, edges]);

  const focus = byId[selected]?.contact || byId[hover]?.contact || null;
  const places = new Set(contacts.map((c) => c.location).filter(Boolean)).size;
  // A gentle nudge toward whoever you haven't seen in the longest while — never a ranking of people.
  const missed = [...contacts].sort((a, b) => new Date(a.lastMet) - new Date(b.lastMet))[0];

  return (
    <div className="grid gap-5 lg:grid-cols-[1fr_300px]">
      <div
        className={`relative h-[460px] sm:h-[540px] rounded-3xl overflow-hidden ${t.glass}`}
        style={{ backgroundImage: `radial-gradient(${t.gridMajor} 1px, transparent 1px)`, backgroundSize: "22px 22px" }}
        onClick={() => setSelected(null)}
      >
        <svg className="absolute inset-0 h-full w-full" viewBox="0 0 100 100" preserveAspectRatio="none">
          {edges.map((e) => {
            const a = byId[e.from], b = byId[e.to];
            const hot = lit && lit.has(e.from) && lit.has(e.to);
            return (
              <line
                key={`${e.from}-${e.to}`}
                x1={a.x} y1={a.y} x2={b.x} y2={b.y}
                stroke={hot ? t.lineHot : t.line}
                strokeWidth={hot ? 1.75 : 1}
                vectorEffect="non-scaling-stroke"
                strokeDasharray={e.from === "me" ? "4 5" : undefined}
                className={hot ? "beet-dash" : ""}
                style={{ transition: "stroke 250ms, opacity 250ms", opacity: lit && !hot ? 0.35 : 1 }}
              />
            );
          })}
        </svg>

        {nodes.map((n) => {
          const dim = lit && !lit.has(n.id);
          const base = "absolute -translate-x-1/2 -translate-y-1/2 transition-all duration-300 cursor-pointer select-none";
          const pos = { left: `${n.x}%`, top: `${n.y}%`, opacity: dim ? 0.3 : 1 };
          const handlers = {
            onMouseEnter: () => setHover(n.id),
            onMouseLeave: () => setHover(null),
            onClick: (ev) => { ev.stopPropagation(); setSelected(n.id === selected ? null : n.id); },
          };

          if (n.type === "me")
            return (
              <div key={n.id} className={base} style={pos} {...handlers}>
                <span className="absolute inset-0 rounded-full beet-ping bg-[#ff5c87]/40" />
                <div className={`relative grid h-16 w-16 place-items-center rounded-full ${ACCENT_GRAD} text-white text-sm font-semibold tracking-wide shadow-[0_0_40px_rgba(255,92,135,0.55)] ring-4 ring-white/10`}>
                  You
                </div>
              </div>
            );

          if (n.type === "hub")
            return (
              <div key={n.id} className={base} style={pos} {...handlers}>
                <div className={`flex items-center gap-1.5 whitespace-nowrap rounded-full px-3 py-1.5 text-xs font-medium ${t.glassStrong} ${t.text} ${selected === n.id ? "ring-2 ring-[#ff5c87]/60" : ""}`}>
                  <MapPin className={`h-3.5 w-3.5 ${t.accent}`} />
                  {n.label}
                </div>
              </div>
            );

          const size = 40 + Math.min(26, Math.sqrt(n.contact.interactions) * 3.4);
          return (
            <div key={n.id} className={`${base} flex flex-col items-center gap-1.5`} style={pos} {...handlers}>
              <div
                className={`grid place-items-center rounded-full font-semibold text-sm ${t.glassStrong} ${t.text} ${selected === n.id ? "ring-2 ring-[#ff5c87]" : ""} ${freshId === n.contact.id ? "beet-pop ring-2 ring-[#ff5c87]" : ""} hover:scale-110 transition-transform`}
                style={{ width: size, height: size }}
              >
                {initials(n.contact.name)}
              </div>
              <span className={`text-[11px] font-medium ${t.muted}`}>{n.label}</span>
            </div>
          );
        })}

        <div className={`absolute left-4 bottom-4 flex items-center gap-4 rounded-full px-3 py-1.5 text-[11px] ${t.chip}`}>
          <span className="flex items-center gap-1.5"><span className={`h-2 w-2 rounded-full ${ACCENT_GRAD}`} />You</span>
          <span className="flex items-center gap-1.5"><MapPin className="h-3 w-3" />Place</span>
          <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-full border border-current" />Person · size = time shared</span>
        </div>
      </div>

      <aside className={`rounded-3xl p-5 ${t.glass} ${t.text}`}>
        {focus ? (
          <ContactDetail key={focus.id} c={focus} t={t} onClose={() => setSelected(null)} onForget={(id) => { setSelected(null); setHover(null); onForget(id); }} />
        ) : (
          <div className="space-y-5">
            <div>
              <p className={`text-[11px] uppercase tracking-[0.18em] ${t.faint}`}>Overview</p>
              <h3 className="mt-1 text-lg font-semibold">Your web</h3>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <Stat t={t} label="People" value={contacts.length} />
              <Stat t={t} label="Places" value={places} />
            </div>
            {missed && (
              <div className={`rounded-2xl p-4 ${t.chip}`}>
                <p className={`text-[11px] uppercase tracking-[0.16em] ${t.faint}`}>Worth a hello</p>
                <p className="mt-1 font-medium">{stageFor(missed).emoji} {missed.name}</p>
                <p className={`text-xs ${t.muted}`}>Last together {relTime(missed.lastMet).toLowerCase()} · {missed.context}</p>
              </div>
            )}
            <p className={`text-xs leading-relaxed ${t.muted}`}>Hover a node to trace its connections. Click to pin details.</p>
          </div>
        )}
      </aside>
    </div>
  );
}

function Stat({ t, label, value }) {
  return (
    <div className={`rounded-2xl p-4 ${t.chip}`}>
      <p className="text-2xl font-semibold tabular-nums">{value}</p>
      <p className={`text-[11px] uppercase tracking-[0.16em] ${t.faint}`}>{label}</p>
    </div>
  );
}

function ContactDetail({ c, t, onClose, onForget }) {
  const s = stageFor(c);
  const [confirming, setConfirming] = useState(false);
  return (
    <div className="space-y-4 beet-fade">
      <div className="flex items-start justify-between">
        <div className="flex items-center gap-3">
          <div className={`grid h-12 w-12 place-items-center rounded-2xl ${ACCENT_GRAD} text-white font-semibold`}>{initials(c.name)}</div>
          <div>
            <h3 className="text-lg font-semibold leading-tight">{c.name}</h3>
            <p className={`text-xs ${t.muted}`}>{c.role}</p>
          </div>
        </div>
        <button onClick={onClose} className={`rounded-full p-1.5 ${t.hover} ${t.muted}`} aria-label="Close"><X className="h-4 w-4" /></button>
      </div>
      <dl className="space-y-2.5 text-sm">
        <Row t={t} icon={MapPin} label="Location" value={c.location || "—"} />
        <Row t={t} icon={Clock} label="Last met" value={relTime(c.lastMet)} />
        <Row t={t} icon={Users} label="Moments shared" value={c.interactions} />
        <Row t={t} icon={Sprout} label="Growth" value={`${s.emoji} ${s.label}`} />
      </dl>
      {c.notes?.[0] && (
        <div className={`rounded-2xl p-3.5 text-[13px] leading-relaxed ${t.chip}`}>
          <p className={`mb-1 text-[10px] uppercase tracking-[0.16em] ${t.faint}`}>Last moment</p>
          “{c.notes[0]}”
        </div>
      )}
      <div className={`border-t pt-3 text-xs ${t.divider}`}>
        {confirming ? (
          <div className="flex items-center justify-between gap-2">
            <span className={t.muted}>Forget everything about {c.name}?</span>
            <span className="flex gap-1.5">
              <button onClick={() => setConfirming(false)} className={`rounded-full px-2.5 py-1 ${t.chip} ${t.hover}`}>Keep</button>
              <button onClick={() => onForget(c.id)} className={`rounded-full px-2.5 py-1 text-white ${ACCENT_GRAD}`}>Forget</button>
            </span>
          </div>
        ) : (
          <button onClick={() => setConfirming(true)} className={`${t.faint} hover:underline`}>Forget this person</button>
        )}
      </div>
    </div>
  );
}

function Row({ t, icon: Icon, label, value }) {
  return (
    <div className="flex items-center justify-between">
      <dt className={`flex items-center gap-2 ${t.muted}`}><Icon className="h-3.5 w-3.5" />{label}</dt>
      <dd className="font-medium tabular-nums">{value}</dd>
    </div>
  );
}

/* ───────────────────────────── Tab 2: Living Garden ───────────────────────────── */

// Plants only grow from real, recorded moments — "Tend" invites you to write one down rather than tapping a counter.
function GardenView({ contacts, t, onTend, freshId }) {
  const [watered, setWatered] = useState(null);
  const sorted = [...contacts].sort((a, b) => b.interactions - a.interactions);

  const tend = (c) => {
    onTend(c);
    setWatered(c.id);
    setTimeout(() => setWatered(null), 700);
  };

  return (
    <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
      {sorted.map((c) => {
        const s = stageFor(c);
        const bloom = s.label === "In Bloom" || s.label === "Mature";
        return (
          <div key={c.id} className={`group relative overflow-hidden rounded-3xl p-5 transition-all duration-300 hover:-translate-y-0.5 ${t.glass} ${t.text} ${freshId === c.id ? "beet-pop ring-2 ring-[#ff5c87]/70" : ""}`}>
            {bloom && <div className="pointer-events-none absolute -right-10 -top-10 h-36 w-36 rounded-full bg-[#ff5c87]/20 blur-3xl" />}
            <div className="flex items-start justify-between">
              <div className={`relative grid h-16 w-16 place-items-center rounded-2xl text-4xl ${t.chip} ${watered === c.id ? "beet-wiggle" : ""}`}>
                {s.emoji}
              </div>
              <span className={`rounded-full px-2.5 py-1 text-[11px] font-medium ${t.chip}`}>{s.label}</span>
            </div>

            <h3 className="mt-4 text-lg font-semibold tracking-tight">{c.name}</h3>
            <p className={`text-[13px] ${t.muted} truncate`}>{c.context}</p>

            {c.notes?.[0] && (
              <p className={`mt-4 line-clamp-2 text-[12.5px] italic leading-relaxed ${t.muted}`}>“{c.notes[0]}”</p>
            )}

            <div className={`mt-4 flex items-center justify-between border-t pt-3.5 text-xs ${t.divider}`}>
              <span className={`flex items-center gap-1 ${t.muted}`}><Clock className="h-3.5 w-3.5" />{relTime(c.lastMet)}</span>
              <button onClick={() => tend(c)} className={`flex items-center gap-1.5 rounded-full px-3 py-1.5 font-medium transition ${t.chip} ${t.hover} active:scale-95`}>
                <Droplets className={`h-3.5 w-3.5 ${t.accent}`} /> Add a moment
              </button>
            </div>
          </div>
        );
      })}
    </div>
  );
}

/* ───────────────────────────── Tab 3: Ledger ───────────────────────────── */

function LedgerView({ contacts, t, freshId }) {
  const [sort, setSort] = useState({ key: "lastMet", dir: "desc" });
  const [q, setQ] = useState("");

  const rows = useMemo(() => {
    const f = q.trim().toLowerCase();
    const list = contacts.filter((c) => !f || [c.name, c.location, c.context].join(" ").toLowerCase().includes(f));
    return list.sort((a, b) => {
      const av = a[sort.key] ?? "", bv = b[sort.key] ?? "";
      const cmp = typeof av === "number" ? av - bv : String(av).localeCompare(String(bv));
      return sort.dir === "asc" ? cmp : -cmp;
    });
  }, [contacts, sort, q]);

  const cols = [
    { key: "name", label: "Name" },
    { key: "location", label: "Location" },
    { key: "context", label: "Context", cls: "hidden md:table-cell" },
    { key: "lastMet", label: "Last Met" },
    { key: "interactions", label: "Moments", cls: "hidden sm:table-cell text-right" },
  ];

  const toggle = (key) => setSort((s) => ({ key, dir: s.key === key && s.dir === "desc" ? "asc" : "desc" }));

  return (
    <div className={`overflow-hidden rounded-3xl ${t.glass} ${t.text}`}>
      <div className={`flex items-center justify-between gap-3 border-b px-5 py-3.5 ${t.divider}`}>
        <p className={`text-xs ${t.muted}`}><span className="font-semibold tabular-nums">{rows.length}</span> {rows.length === 1 ? "person" : "people"}</p>
        <label className={`flex items-center gap-2 rounded-full px-3 py-1.5 ${t.chip}`}>
          <Search className="h-3.5 w-3.5 opacity-60" />
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Filter…" className={`w-32 sm:w-48 bg-transparent text-xs outline-none ${t.placeholder}`} />
        </label>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-[13px]">
          <thead>
            <tr className={`border-b ${t.divider}`}>
              {cols.map((c) => (
                <th key={c.key} className={`px-5 py-2.5 text-[10px] font-semibold uppercase tracking-[0.16em] ${t.faint} ${c.cls || ""}`}>
                  <button onClick={() => toggle(c.key)} className="inline-flex items-center gap-1 hover:opacity-100">
                    {c.label}
                    {sort.key === c.key && (sort.dir === "asc" ? <ChevronUp className="h-3 w-3" /> : <ChevronDown className="h-3 w-3" />)}
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((c) => (
              <tr key={c.id} className={`border-b last:border-0 transition-colors ${t.divider} ${t.hover} ${freshId === c.id ? "beet-row" : ""}`}>
                <td className="px-5 py-3">
                  <div className="flex items-center gap-2.5">
                    <span className={`grid h-7 w-7 place-items-center rounded-full text-[10px] font-semibold ${t.chip}`}>{initials(c.name)}</span>
                    <span className="font-medium">{c.name}</span>
                    <span className="text-sm leading-none">{stageFor(c).emoji}</span>
                  </div>
                </td>
                <td className={`px-5 py-3 ${t.muted}`}>{c.location || "—"}</td>
                <td className={`px-5 py-3 ${t.muted} hidden md:table-cell max-w-[280px] truncate`}>{c.context}</td>
                <td className="px-5 py-3 tabular-nums">{relTime(c.lastMet)}</td>
                <td className={`px-5 py-3 text-right tabular-nums hidden sm:table-cell ${t.muted}`}>{c.interactions}</td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr><td colSpan={5} className={`px-5 py-10 text-center ${t.faint}`}>No matches.</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/* ───────────────────────────── Tab 4: Atlas ───────────────────────────── */

const KNOWN_PLACES = {
  "Oceanside Gym": { x: 34, y: 22 },
  "Carlsbad Coffee Shop": { x: 47, y: 50 },
  "Encinitas Farmers Market": { x: 57, y: 79 },
};

function placePos(name) {
  if (KNOWN_PLACES[name]) return KNOWN_PLACES[name];
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return { x: 60 + (h % 28), y: 14 + ((h >> 5) % 70) };
}

function AtlasView({ contacts, t }) {
  const places = useMemo(() => {
    const m = {};
    contacts.forEach((c) => c.location && (m[c.location] ||= []).push(c));
    return Object.entries(m).map(([name, people]) => ({ name, people, ...placePos(name) }));
  }, [contacts]);
  const [sel, setSel] = useState(null);
  const active = places.find((p) => p.name === sel);

  return (
    <div className="grid gap-5 lg:grid-cols-[1fr_300px]">
      <div
        className={`relative h-[460px] sm:h-[540px] overflow-hidden rounded-3xl ${t.glass}`}
        style={{
          backgroundImage: `linear-gradient(${t.gridMajor} 1px, transparent 1px), linear-gradient(90deg, ${t.gridMajor} 1px, transparent 1px), linear-gradient(${t.grid} 1px, transparent 1px), linear-gradient(90deg, ${t.grid} 1px, transparent 1px)`,
          backgroundSize: "80px 80px, 80px 80px, 16px 16px, 16px 16px",
        }}
        onClick={() => setSel(null)}
      >
        <svg className="absolute inset-0 h-full w-full" viewBox="0 0 100 100" preserveAspectRatio="none">
          <path d="M0 0 L20 0 C 24 18, 26 30, 33 44 S 40 72, 46 100 L0 100 Z" fill={t.ocean} />
          <path d="M20 0 C 24 18, 26 30, 33 44 S 40 72, 46 100" fill="none" stroke={t.lineHot} strokeOpacity="0.35" strokeWidth="1.2" vectorEffect="non-scaling-stroke" />
          <path d="M30 0 C 36 30, 44 55, 54 100" fill="none" stroke={t.road} strokeWidth="5" vectorEffect="non-scaling-stroke" />
          <path d="M70 0 C 66 35, 74 60, 72 100" fill="none" stroke={t.road} strokeWidth="5" vectorEffect="non-scaling-stroke" />
          <path d="M28 36 L100 30 M38 62 L100 66" fill="none" stroke={t.road} strokeWidth="2.5" vectorEffect="non-scaling-stroke" />
        </svg>
        <span className={`absolute left-[6%] top-1/2 -rotate-90 text-[10px] uppercase italic tracking-[0.4em] ${t.faint}`}>Pacific Ocean</span>
        <div className={`absolute right-4 top-4 grid h-10 w-10 place-items-center rounded-full ${t.chip}`}>
          <Navigation className="h-4 w-4 -rotate-45" />
        </div>
        <div className={`absolute bottom-4 right-4 flex items-center gap-2 text-[10px] ${t.faint}`}>
          <span className="h-1 w-12 rounded-full bg-current" /> 1 mi
        </div>

        {places.map((p) => (
          <button
            key={p.name}
            onClick={(e) => { e.stopPropagation(); setSel(p.name === sel ? null : p.name); }}
            className="group absolute -translate-x-1/2 -translate-y-full"
            style={{ left: `${p.x}%`, top: `${p.y}%` }}
          >
            <span className="absolute left-1/2 top-full h-2 w-6 -translate-x-1/2 -translate-y-1 rounded-full bg-black/30 blur-[3px]" />
            <span className="absolute left-1/2 top-full h-8 w-8 -translate-x-1/2 -translate-y-1/2 rounded-full beet-ping bg-[#ff5c87]/40" />
            <div className="flex flex-col items-center">
              <div className={`mb-1.5 flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1 text-[11px] font-medium transition ${t.glassStrong} ${t.text} ${sel === p.name ? "ring-2 ring-[#ff5c87]" : "opacity-90 group-hover:opacity-100"}`}>
                {p.name}
                <span className={`rounded-full px-1.5 text-[10px] tabular-nums ${ACCENT_GRAD} text-white`}>{p.people.length}</span>
              </div>
              <div className={`grid h-9 w-9 place-items-center rounded-full rounded-br-none rotate-45 ${ACCENT_GRAD} shadow-[0_6px_20px_rgba(214,40,90,0.55)] transition group-hover:scale-110`}>
                <MapPin className="h-4 w-4 -rotate-45 text-white" />
              </div>
            </div>
          </button>
        ))}
      </div>

      <aside className={`rounded-3xl p-5 ${t.glass} ${t.text}`}>
        <p className={`text-[11px] uppercase tracking-[0.18em] ${t.faint}`}>{active ? "Place" : "Places"}</p>
        <h3 className="mt-1 text-lg font-semibold">{active ? active.name : `${places.length} locations`}</h3>
        <div className="mt-4 space-y-2">
          {(active ? active.people.map((c) => ({ key: c.id, title: c.name, sub: c.context, right: relTime(c.lastMet) }))
                   : places.map((p) => ({ key: p.name, title: p.name, sub: p.people.map((c) => c.name).join(", "), right: p.people.length, onClick: () => setSel(p.name) }))
          ).map((r) => (
            <button key={r.key} onClick={r.onClick} className={`flex w-full items-center justify-between gap-3 rounded-2xl px-3.5 py-3 text-left transition ${t.chip} ${t.hover}`}>
              <span className="min-w-0">
                <span className="block text-sm font-medium truncate">{r.title}</span>
                <span className={`block text-xs truncate ${t.muted}`}>{r.sub}</span>
              </span>
              <span className={`shrink-0 text-xs tabular-nums ${t.muted}`}>{r.right}</span>
            </button>
          ))}
        </div>
        {active && (
          <button onClick={() => setSel(null)} className={`mt-4 text-xs ${t.accent} hover:underline`}>← All places</button>
        )}
      </aside>
    </div>
  );
}

/* ───────────────────────────── App shell ───────────────────────────── */

const EXAMPLES = [
  "Met Sarah, head coach at Oceanside Gym",
  "Coffee with Devin at Carlsbad Coffee Shop",
  "Caught up with Tara after spin class",
];

export default function Beet() {
  const [dark, setDark] = useState(true);
  const [tab, setTab] = useState("network");
  const [contacts, setContacts] = useState(SEED);
  const [draft, setDraft] = useState("");
  const [parsing, setParsing] = useState(false);
  const [toast, setToast] = useState(null);
  const [freshId, setFreshId] = useState(null);
  const inputRef = useRef(null);
  const t = dark ? THEMES.dark : THEMES.light;
  const meta = TABS.find((x) => x.id === tab);

  useEffect(() => {
    const onKey = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        inputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => {
    if (!toast) return;
    const id = setTimeout(() => setToast(null), 3400);
    return () => clearTimeout(id);
  }, [toast]);

  useEffect(() => {
    if (!freshId) return;
    const id = setTimeout(() => setFreshId(null), 2400);
    return () => clearTimeout(id);
  }, [freshId]);

  const submit = (e) => {
    e?.preventDefault();
    const text = draft.trim();
    if (!text || parsing) return;
    setParsing(true);

    setTimeout(() => {
      const p = parseEntry(text);
      const now = new Date().toISOString();
      const existing = p.name && contacts.find((c) => c.name.toLowerCase() === p.name.toLowerCase());

      if (existing) {
        setContacts((prev) =>
          prev.map((c) =>
            c.id === existing.id
              ? { ...c, interactions: c.interactions + 1, lastMet: now, location: p.location || c.location, notes: [text, ...(c.notes || [])] }
              : c
          )
        );
        setFreshId(existing.id);
        setToast({ kind: "update", name: existing.name, detail: p.location || existing.location || "Saved to your garden" });
      } else {
        const id = Date.now();
        setContacts((prev) => [
          ...prev,
          { id, name: p.name || "Someone new", role: p.role || "New acquaintance", location: p.location, context: p.context, lastMet: now, interactions: 1, circle: "network", notes: [text] },
        ]);
        setFreshId(id);
        setToast({ kind: "new", name: p.name || "someone new", detail: [p.role, p.location].filter(Boolean).join(" · ") || "A new seed in your garden" });
      }
      setDraft("");
      setParsing(false);
    }, 800);
  };

  const tend = (c) => {
    setDraft(`Caught up with ${c.name} — `);
    inputRef.current?.focus();
  };

  const forget = (id) => setContacts((prev) => prev.filter((c) => c.id !== id));

  return (
    <div className={`relative min-h-screen font-sans antialiased ${t.text}`} style={{ fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, sans-serif" }}>
      <style>{`
        @keyframes beet-ping { 0% { transform: scale(1); opacity: .7 } 80%,100% { transform: scale(1.9); opacity: 0 } }
        .beet-ping { animation: beet-ping 2.6s cubic-bezier(0,0,.2,1) infinite; }
        @keyframes beet-dash { to { stroke-dashoffset: -18 } }
        .beet-dash { stroke-dasharray: 5 4; animation: beet-dash 1s linear infinite; }
        @keyframes beet-pop { 0% { transform: scale(.6); opacity: 0 } 60% { transform: scale(1.08) } 100% { transform: scale(1); opacity: 1 } }
        .beet-pop { animation: beet-pop .6s cubic-bezier(.2,.9,.3,1.3) both; }
        @keyframes beet-fade { from { opacity: 0; transform: translateY(6px) } to { opacity: 1; transform: none } }
        .beet-fade { animation: beet-fade .35s ease-out both; }
        @keyframes beet-wiggle { 0%,100% { transform: rotate(0) } 25% { transform: rotate(-10deg) scale(1.1) } 75% { transform: rotate(10deg) scale(1.1) } }
        .beet-wiggle { animation: beet-wiggle .6s ease-in-out; }
        @keyframes beet-row { from { background: rgba(255,92,135,.22) } to { background: transparent } }
        .beet-row { animation: beet-row 2.4s ease-out; }
        @keyframes beet-shimmer { from { transform: translateX(-100%) } to { transform: translateX(300%) } }
        .beet-shimmer { animation: beet-shimmer 1s ease-in-out infinite; }
      `}</style>

      {/* Backgrounds — both layers mounted so the theme switch cross-fades */}
      <div className={`fixed inset-0 -z-20 bg-gradient-to-br from-[#4a0e1e] via-[#1a050a] to-black transition-opacity duration-700 ${dark ? "opacity-100" : "opacity-0"}`} />
      <div className={`fixed inset-0 -z-20 bg-gradient-to-br from-white via-[#fff0f3] to-[#8a1c38] transition-opacity duration-700 ${dark ? "opacity-0" : "opacity-100"}`} />
      <div className="pointer-events-none fixed -left-32 top-24 -z-10 h-96 w-96 rounded-full bg-[#ff5c87]/15 blur-[120px]" />
      <div className="pointer-events-none fixed bottom-0 right-0 -z-10 h-[28rem] w-[28rem] rounded-full bg-[#8a1c38]/25 blur-[140px]" />

      {/* Top nav */}
      <header className="sticky top-0 z-30 px-4 pt-4">
        <nav className={`mx-auto flex max-w-6xl items-center justify-between gap-3 rounded-2xl px-3 py-2.5 sm:px-4 ${t.glassStrong}`}>
          <div className="flex items-center gap-2.5">
            <div className={`grid h-9 w-9 place-items-center rounded-xl ${ACCENT_GRAD} shadow-[0_4px_20px_rgba(214,40,90,0.5)]`}>
              <Sprout className="h-5 w-5 text-white" />
            </div>
            <div className="leading-none">
              <span className="text-lg font-semibold tracking-tight">Beet</span>
              <span className={`hidden sm:block text-[10px] uppercase tracking-[0.22em] ${t.faint} mt-0.5`}>A living garden</span>
            </div>
          </div>

          <div className={`flex items-center gap-1 rounded-xl p-1 ${dark ? "bg-black/20" : "bg-white/30"}`}>
            {TABS.map(({ id, label, icon: Icon }) => (
              <button
                key={id}
                onClick={() => setTab(id)}
                title={label}
                className={`flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-sm font-medium transition-all sm:px-3.5 ${tab === id ? t.tabActive : t.tabIdle}`}
              >
                <Icon className="h-4 w-4" />
                <span className="hidden md:inline">{label}</span>
              </button>
            ))}
          </div>

          <button
            onClick={() => setDark((d) => !d)}
            aria-label="Toggle theme"
            className={`relative flex h-9 w-16 items-center rounded-full p-1 transition-colors ${dark ? "bg-white/10" : "bg-[#8a1c38]/10"}`}
          >
            <span className={`grid h-7 w-7 place-items-center rounded-full shadow-md transition-transform duration-300 ${dark ? "translate-x-7 bg-[#2a0a14] text-rose-100" : "translate-x-0 bg-white text-[#b3214a]"}`}>
              {dark ? <Moon className="h-3.5 w-3.5" /> : <Sun className="h-3.5 w-3.5" />}
            </span>
          </button>
        </nav>
      </header>

      {/* Content */}
      <main className="mx-auto max-w-6xl px-4 pb-48 pt-8">
        <div key={tab} className="beet-fade">
          <div className="mb-6 flex flex-wrap items-end justify-between gap-3">
            <div>
              <p className={`text-[11px] uppercase tracking-[0.22em] ${t.accent}`}>{meta.label}</p>
              <h1 className="mt-1 text-3xl font-semibold tracking-tight sm:text-4xl">{meta.title}</h1>
              <p className={`mt-1.5 text-sm ${t.muted}`}>{meta.sub}</p>
            </div>
            <div className={`flex items-center gap-2 rounded-full px-3 py-1.5 text-xs ${t.chip}`}>
              <Users className="h-3.5 w-3.5" />
              <span className="tabular-nums font-medium">{contacts.length}</span> people
              <span className="opacity-40">·</span>
              <span className="tabular-nums font-medium">{contacts.reduce((s, c) => s + c.interactions, 0)}</span> moments shared
            </div>
          </div>

          {tab === "network" && <NetworkView contacts={contacts} t={t} freshId={freshId} onForget={forget} />}
          {tab === "garden" && <GardenView contacts={contacts} t={t} onTend={tend} freshId={freshId} />}
          {tab === "ledger" && <LedgerView contacts={contacts} t={t} freshId={freshId} />}
          {tab === "atlas" && <AtlasView contacts={contacts} t={t} />}
        </div>
      </main>

      {/* Toast */}
      {toast && (
        <div className="fixed inset-x-0 bottom-36 z-40 flex justify-center px-4">
          <div key={toast.name + toast.detail} className={`beet-fade flex items-center gap-3 rounded-2xl px-4 py-2.5 text-sm ${t.glassStrong} ${t.text}`}>
            <span className={`grid h-6 w-6 place-items-center rounded-full ${ACCENT_GRAD}`}><Check className="h-3.5 w-3.5 text-white" /></span>
            <span>
              <span className="font-semibold">{toast.kind === "new" ? `You met ${toast.name}` : `Another moment with ${toast.name}`}</span>
              <span className={`ml-2 ${t.muted}`}>{toast.detail}</span>
            </span>
          </div>
        </div>
      )}

      {/* Bottom input */}
      <div className="fixed inset-x-0 bottom-0 z-30 px-4 pb-5 pt-10" style={{ background: dark ? "linear-gradient(to top, rgba(0,0,0,0.55), transparent)" : "linear-gradient(to top, rgba(138,28,56,0.35), transparent)" }}>
        <div className="mx-auto max-w-3xl">
          <div className="mb-2.5 flex gap-2 overflow-x-auto pb-0.5 [scrollbar-width:none]">
            {EXAMPLES.map((ex) => (
              <button key={ex} onClick={() => { setDraft(ex); inputRef.current?.focus(); }} className={`shrink-0 rounded-full px-3 py-1 text-[11px] transition ${t.chip} ${t.hover}`}>
                {ex}
              </button>
            ))}
          </div>
          <form onSubmit={submit} className={`relative flex items-center gap-2 overflow-hidden rounded-2xl p-2 pl-4 ${t.glassStrong} focus-within:ring-2 focus-within:ring-[#ff5c87]/50 transition`}>
            <Sparkles className={`h-5 w-5 shrink-0 ${t.accent} ${parsing ? "animate-spin" : ""}`} />
            <input
              ref={inputRef}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              disabled={parsing}
              placeholder="Log a connection or encounter…"
              className={`min-w-0 flex-1 bg-transparent py-2.5 text-[15px] outline-none ${t.text} ${t.placeholder}`}
            />
            <kbd className={`hidden sm:inline rounded-md px-1.5 py-0.5 text-[10px] font-medium ${t.chip}`}>⌘K</kbd>
            <button
              type="submit"
              disabled={!draft.trim() || parsing}
              className={`grid h-10 w-10 shrink-0 place-items-center rounded-xl text-white transition ${ACCENT_GRAD} shadow-[0_4px_18px_rgba(214,40,90,0.5)] hover:brightness-110 active:scale-95 disabled:opacity-40 disabled:shadow-none`}
              aria-label="Log encounter"
            >
              <ArrowUp className="h-5 w-5" />
            </button>
            {parsing && (
              <div className="absolute inset-x-0 bottom-0 h-0.5 overflow-hidden">
                <div className={`h-full w-1/3 beet-shimmer ${ACCENT_GRAD}`} />
              </div>
            )}
          </form>
          <p className={`mt-2 text-center text-[11px] ${t.faint}`}>
            {parsing ? "Remembering this moment…" : "Private to you. Your notes about people never leave this device."}
          </p>
        </div>
      </div>
    </div>
  );
}
