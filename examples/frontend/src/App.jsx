import React, { useEffect, useState } from "react";

const styles = {
  page: { fontFamily: "system-ui, sans-serif", maxWidth: 720, margin: "40px auto", padding: 24, color: "#1f2937" },
  card: { padding: 16, border: "1px solid #e5e7eb", borderRadius: 8, marginTop: 16, background: "#f9fafb" },
  pill: (ok) => ({
    display: "inline-block",
    padding: "2px 8px",
    borderRadius: 12,
    background: ok ? "#dcfce7" : "#fee2e2",
    color: ok ? "#166534" : "#991b1b",
    fontSize: 12,
    marginLeft: 8,
  }),
};

function useApi(path) {
  const [state, setState] = useState({ status: "loading", data: null, error: null });
  useEffect(() => {
    let cancel = false;
    fetch(path)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((data) => !cancel && setState({ status: "ok", data, error: null }))
      .catch((err) => !cancel && setState({ status: "fail", data: null, error: String(err) }));
    return () => {
      cancel = true;
    };
  }, [path]);
  return state;
}

export default function App() {
  const hello = useApi("/api/hello");
  const items = useApi("/api/items");

  return (
    <div style={styles.page}>
      <h1>IaC Copilot Demo</h1>
      <p>
        React frontend served by nginx, proxying <code>/api</code> to the backend Service inside the cluster.
      </p>

      <div style={styles.card}>
        <strong>/api/hello</strong>
        <span style={styles.pill(hello.status === "ok")}>{hello.status}</span>
        <pre>{JSON.stringify(hello.data ?? hello.error, null, 2)}</pre>
      </div>

      <div style={styles.card}>
        <strong>/api/items</strong>
        <span style={styles.pill(items.status === "ok")}>{items.status}</span>
        <pre>{JSON.stringify(items.data ?? items.error, null, 2)}</pre>
      </div>
    </div>
  );
}
