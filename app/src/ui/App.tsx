import { useEffect, useState } from "react";
import { Preview } from "./CoReview";
import { Detail } from "./Detail";
import { About, Footer, Guide, Landing, REPO } from "./Guide";
import { ago, api, type Data, type Me, short } from "./lib";
import { Overview } from "./Overview";
import { Queue } from "./Queue";
import { Usage } from "./Usage";

// The #/route as a path, so GA4 reports /i/170 rather than one page for everything.
const pageView = () => (window as unknown as { gtag?: (...a: unknown[]) => void }).gtag?.("event", "page_view",
  { page_location: location.origin + (location.hash.slice(1) || "/"), page_title: document.title });

const useHash = () => {
  const [h, setH] = useState(location.hash.slice(1) || "/");
  useEffect(() => {
    pageView();
    const f = () => { setH(location.hash.slice(1) || "/"); scrollTo(0, 0); pageView(); };
    addEventListener("hashchange", f);
    return () => removeEventListener("hashchange", f);
  }, []);
  return h;
};

type State = { me?: Me; data?: Data; error?: string; status?: number };

export function App() {
  const [s, setS] = useState<State>({});
  const route = useHash();
  useEffect(() => {
    const load = () => api<Me>("/api/me")
      .then(async (me) => setS({ me, data: me.allowed ? await api<Data>("/api/data") : undefined }))
      .catch((e) => setS({ error: e.message, status: e.status }));
    load();
    const t = setInterval(load, 5 * 60e3); // the snapshot refreshes every 5 min
    return () => clearInterval(t);
  }, []);

  if (s.status === 401) return <Landing route={route} />;
  if (s.error) return <Center><div className="banner err">Couldn’t load data: {s.error}</div></Center>;
  if (!s.me) return <Center><p className="muted">Loading…</p></Center>;
  const { me, data } = s;
  if (!me.allowed) return <Center><div><h1>No access</h1><p className="muted">Signed in as <b className="mono">{me.login}</b>. This app is for
    reviewers with open assignments on {me.repo} and for its triage team.</p><SignOut dark={false} /></div></Center>;
  if (!data) return <Center><p className="muted">Loading…</p></Center>;

  let page, nav = "queue";
  const m = route.match(/^\/(i|r|preview)\/([^/]+)/);
  if (m?.[1] === "preview") return <main><Preview n={Number(m[2])} me={me} /></main>;
  if (route === "/guide") { page = <Guide />; nav = "guide"; }
  else if (route === "/about") { page = <About />; nav = "about"; }
  else if (route === "/usage" && me.admin) { page = <Usage />; nav = "usage"; }
  else if (m?.[1] === "i") page = <Detail n={Number(m[2])} data={data} me={me} />;
  else if (m?.[1] === "r" && me.admin) { page = <Queue data={data} me={me} login={decodeURIComponent(m[2])} />; nav = ""; }
  else if (route === "/queue" || !me.admin) page = <Queue data={data} me={me} login={me.login} />;
  else { page = <Overview data={data} me={me} />; nav = "overview"; }

  const left = Math.ceil((new Date(me.deadline).getTime() - Date.now()) / 864e5);
  return (
    <>
      <header className="bar">
        <div className="brand"><span className="logo" aria-hidden="true">BR</span><span>Bioconductor Reviews</span></div>
        <nav aria-label="Main">
          {me.admin && <a href="#/" aria-current={nav === "overview" ? "page" : undefined}>Overview</a>}
          <a href={me.admin ? "#/queue" : "#/"} aria-current={nav === "queue" ? "page" : undefined}>My queue</a>
          {me.admin && <a href="#/usage" aria-current={nav === "usage" ? "page" : undefined}>Co-review usage</a>}
          <a href="#/guide" aria-current={nav === "guide" ? "page" : undefined}>Guide</a>
          <a href="#/about" aria-current={nav === "about" ? "page" : undefined}>About</a>
          <a href={REPO}>★ Star on GitHub</a>
        </nav>
        <div className="right">
          {/* ponytail: the issue form applies the review-app label; ?labels= only works for repo triagers */}
          <a className="btn primary" target="_blank" rel="noopener noreferrer"
            href={`https://github.com/seandavi/bioc-contrib-intelligence/issues/new?template=review-app.yml&where=${encodeURIComponent(location.hash || "#/")}`}>
            Feedback / report an issue ↗</a>
          <span title={data.generated_at}>Data as of {short(data.generated_at)}, {data.generated_at.slice(11, 16)} UTC · {ago(data.generated_at)} · refreshes every 5 min</span>
          <span className="who"><img className="avatar" alt="" src={`https://github.com/${me.login}.png?size=48`} />{me.login}
            {me.admin && <span className="tag tag-admin">Admin</span>}</span>
          <SignOut dark />
        </div>
      </header>
      {left >= 0 && (
        <div className="deadline"><b>{me.deadline_label} deadline</b>
          <span>{new Date(me.deadline).toUTCString().slice(0, 16)} · <span className="mono"><b>{left} d</b></span> away</span></div>
      )}
      <main>{page}</main>
      <Footer />
    </>
  );
}

const Center = ({ children }: { children: React.ReactNode }) => <div className="center">{children}</div>;

function SignOut({ dark }: { dark: boolean }) {
  const out = () => fetch("/auth/logout", { method: "POST" }).then(() => location.assign("/"));
  return <button type="button" className={dark ? "linkbtn" : "btn"} onClick={out}>Sign out</button>;
}
