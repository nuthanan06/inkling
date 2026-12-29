import { useEffect, useState } from "react";
import { track } from "@inkling/web";
import { api, timed } from "../api";
import { DelegateTable, type Delegate } from "../components/DelegateTable";

const EXPORT_TYPES = ["delegates", "delegations", "assignments", "financial"] as const;

export function DelegatesPage() {
  const [delegates, setDelegates] = useState<Delegate[]>([]);

  useEffect(() => {
    timed<Delegate[]>("delegates", "/api/delegates").then(setDelegates);
  }, []);

  async function exportCsv(exportType: (typeof EXPORT_TYPES)[number]) {
    track("csv_export_clicked", { export_type: exportType });
    const csv = await api<string>(`/api/export/${exportType}`, { method: "POST" });
    download(`${exportType}.csv`, csv);
  }

  return (
    <main>
      <h1>Delegates</h1>
      {EXPORT_TYPES.map((type) => (
        <button key={type} onClick={() => exportCsv(type)}>
          Export {type}
        </button>
      ))}
      <DelegateTable delegates={delegates} />
    </main>
  );
}

function download(name: string, text: string) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([text], { type: "text/csv" }));
  link.download = name;
  link.click();
}
