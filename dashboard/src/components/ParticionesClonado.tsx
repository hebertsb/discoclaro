import { useEffect, useState } from "react";
import {
  ApiError,
  browseCloneDir,
  cancelCloneJobNow,
  changeDriveLetterNow,
  createPartitionNow,
  extendPartitionNow,
  fetchCloneStatus,
  fetchCloneTargets,
  fetchPartitions,
  openInExplorer,
  shrinkPartitionNow,
  startCloneJobNow,
} from "../api/client";
import type {
  BrowseResultOut,
  CloneJobOut,
  CloneTargetsOverviewOut,
  PartitionSegmentOut,
  PartitionsOverviewOut,
  PhysicalDiskLayoutOut,
} from "../api/types";
import { formatGb } from "../format";
import "../styles/bento.css";
import "../styles/terminal.css";

type SubTab = "partitions" | "discodrop";

const SEG_COLORS: Record<PartitionSegmentOut["kind"], string> = {
  system_os: "linear-gradient(135deg, #2563eb 0%, #3b82f6 100%)",
  data: "linear-gradient(135deg, #059669 0%, #10b981 100%)",
  protected: "linear-gradient(135deg, #475569 0%, #64748b 100%)",
  unallocated: "transparent",
};

export default function ParticionesClonado() {
  const [tab, setTab] = useState<SubTab>("partitions");
  const [partData, setPartData] = useState<PartitionsOverviewOut | null>(null);
  const [partLoading, setPartLoading] = useState(true);

  const [cloneData, setCloneData] = useState<CloneTargetsOverviewOut | null>(
    null,
  );
  const [cloneLoading, setCloneLoading] = useState(true);

  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [banner, setBanner] = useState<string | null>(null);

  // Inputs por partición / disco
  const [shrinkInputs, setShrinkInputs] = useState<Record<string, string>>({});
  const [letterInputs, setLetterInputs] = useState<Record<string, string>>({});
  const [createLabel, setCreateLabel] = useState<Record<number, string>>({});
  const [createFs, setCreateFs] = useState<Record<number, "NTFS" | "exFAT">>(
    {},
  );
  const [createSizeGb, setCreateSizeGb] = useState<Record<number, string>>({});

  // Estado DiscoDrop / Clonador visual (sin escribir rutas a mano)
  const [browsePath, setBrowsePath] = useState("");
  const [browseData, setBrowseData] = useState<BrowseResultOut | null>(null);
  const [browseLoading, setBrowseLoading] = useState(false);
  const [browseQuery, setBrowseQuery] = useState("");
  const [browseType, setBrowseType] = useState<"all" | "dirs" | "files">("all");
  const [browseSort, setBrowseSort] = useState<
    "default" | "name_asc" | "name_desc" | "size_desc" | "size_asc"
  >("default");
  const [selectedPaths, setSelectedPaths] = useState<string[]>([]);
  const [destRoot, setDestRoot] = useState("");
  const [cloneMode, setCloneMode] = useState<"mirror" | "move_verified">(
    "mirror",
  );
  const [subfolderName, setSubfolderName] = useState("");
  const [activeJob, setActiveJob] = useState<CloneJobOut | null>(null);

  const openBrowseDir = (targetPath: string) => {
    setBrowsePath(targetPath);
    setBrowseLoading(true);
    browseCloneDir(targetPath)
      .then((res) => setBrowseData(res))
      .catch(() => setBrowseData(null))
      .finally(() => setBrowseLoading(false));
  };

  const toggleSelectedPath = (path: string) => {
    setSelectedPaths((prev) =>
      prev.includes(path) ? prev.filter((p) => p !== path) : [...prev, path],
    );
  };

  const loadPartitions = (refresh = false) => {
    setPartLoading(true);
    fetchPartitions(refresh)
      .then((res) => setPartData(res))
      .catch(() => setPartData({ disks: [], available_letters: [] }))
      .finally(() => setPartLoading(false));
  };

  const loadCloneTargets = () => {
    setCloneLoading(true);
    fetchCloneTargets()
      .then((res) => {
        setCloneData(res);
        if (!destRoot && res.volumes.length > 0) {
          setDestRoot(res.volumes[0].root);
        }
        if (!browsePath && res.volumes.length > 0) {
          openBrowseDir(res.volumes[0].root);
        }
      })
      .catch(() => setCloneData({ volumes: [], quick_sources: [] }))
      .finally(() => setCloneLoading(false));
  };

  useEffect(() => {
    loadPartitions();
    loadCloneTargets();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Polling del trabajo de clonado mientras esté activo
  useEffect(() => {
    if (!activeJob || activeJob.status !== "running") return;
    const id = window.setInterval(() => {
      fetchCloneStatus(activeJob.job_id)
        .then((next) => {
          setActiveJob(next);
          if (next.status !== "running") {
            loadPartitions();
            loadCloneTargets();
          }
        })
        .catch(() => {
          // ignore transient poll error
        });
    }, 800);
    return () => window.clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeJob?.job_id, activeJob?.status]);

  function errText(error: unknown, fallback: string): string {
    if (error instanceof ApiError) {
      if (error.detail === "action_declined") {
        return "Cancelaste la confirmación en la ventana nativa de Windows.";
      }
      if (error.detail) return error.detail;
    }
    return fallback;
  }

  async function handleShrink(seg: PartitionSegmentOut) {
    if (!seg.drive_letter) return;
    const raw = shrinkInputs[seg.drive_letter] ?? "10";
    const gb = Number.parseFloat(raw.replace(",", "."));
    if (!Number.isFinite(gb) || gb < 1) {
      setBanner("Indica una cantidad válida en GB (mínimo 1 GB).");
      return;
    }
    setBusyKey(`shrink-${seg.drive_letter}`);
    setBanner(null);
    try {
      const res = await shrinkPartitionNow(seg.drive_letter, gb);
      setBanner(`✓ ${res.message}`);
      loadPartitions();
    } catch (e: unknown) {
      setBanner(errText(e, "No se pudo reducir la partición."));
    } finally {
      setBusyKey(null);
    }
  }

  async function handleExtend(seg: PartitionSegmentOut) {
    if (!seg.drive_letter) return;
    setBusyKey(`extend-${seg.drive_letter}`);
    setBanner(null);
    try {
      const res = await extendPartitionNow(seg.drive_letter);
      setBanner(`✓ ${res.message}`);
      loadPartitions();
    } catch (e: unknown) {
      setBanner(errText(e, "No se pudo extender la partición."));
    } finally {
      setBusyKey(null);
    }
  }

  async function handleChangeLetter(seg: PartitionSegmentOut) {
    if (!seg.drive_letter) return;
    const target = letterInputs[seg.drive_letter];
    if (!target) {
      setBanner("Selecciona primero la nueva letra disponible.");
      return;
    }
    setBusyKey(`letter-${seg.drive_letter}`);
    setBanner(null);
    try {
      const res = await changeDriveLetterNow(seg.drive_letter, target);
      setBanner(`✓ ${res.message}`);
      loadPartitions();
      loadCloneTargets();
    } catch (e: unknown) {
      setBanner(errText(e, "No se pudo cambiar la letra de unidad."));
    } finally {
      setBusyKey(null);
    }
  }

  async function handleCreatePartition(disk: PhysicalDiskLayoutOut) {
    const label = (createLabel[disk.disk_number] ?? "NuevoVolumen").trim();
    const fs = createFs[disk.disk_number] ?? "NTFS";
    const rawSize = (createSizeGb[disk.disk_number] ?? "").trim();
    const sizeGb = rawSize ? Number.parseFloat(rawSize.replace(",", ".")) : null;
    if (sizeGb !== null && (!Number.isFinite(sizeGb) || sizeGb < 0.2)) {
      setBanner("El tamaño en GB debe ser un número mayor a 0.2 GB o vacío para usar todo.");
      return;
    }
    setBusyKey(`create-${disk.disk_number}`);
    setBanner(null);
    try {
      const res = await createPartitionNow({
        disk_number: disk.disk_number,
        size_gb: sizeGb,
        label: label || "NuevoVolumen",
        file_system: fs,
      });
      setBanner(`✓ ${res.message}`);
      loadPartitions();
      loadCloneTargets();
    } catch (e: unknown) {
      setBanner(errText(e, "No se pudo crear la nueva partición."));
    } finally {
      setBusyKey(null);
    }
  }

  async function handleStartClone() {
    if (selectedPaths.length === 0 || !destRoot.trim()) {
      setBanner(
        "Marca al menos una carpeta, archivo o unidad de origen y elige un disco destino.",
      );
      return;
    }
    setBusyKey("clone-start");
    setBanner(null);
    try {
      const job = await startCloneJobNow({
        source_paths: selectedPaths,
        destination_root: destRoot.trim(),
        mode: cloneMode,
        subfolder_name: subfolderName.trim() || undefined,
      });
      setActiveJob(job);
      setBanner("✓ Transferencia iniciada con Robocopy multihilo (16 hilos).");
    } catch (e: unknown) {
      setBanner(errText(e, "No se pudo iniciar la clonación."));
    } finally {
      setBusyKey(null);
    }
  }

  async function handleCancelClone() {
    if (!activeJob) return;
    try {
      const next = await cancelCloneJobNow(activeJob.job_id);
      setActiveJob(next);
    } catch {
      // ignore
    }
  }

  const portableCount =
    cloneData?.volumes.filter((v) => v.is_removable).length ?? 0;

  const browseQ = browseQuery.trim().toLowerCase();
  const filteredBrowseEntries = (browseData?.entries ?? [])
    .filter((entry) => {
      if (browseType === "dirs" && !entry.is_dir) return false;
      if (browseType === "files" && entry.is_dir) return false;
      if (browseQ && !entry.name.toLowerCase().includes(browseQ)) return false;
      return true;
    })
    .slice()
    .sort((a, b) => {
      switch (browseSort) {
        case "name_asc":
          return a.name.localeCompare(b.name, "es");
        case "name_desc":
          return b.name.localeCompare(a.name, "es");
        case "size_desc":
          return b.size_bytes - a.size_bytes || a.name.localeCompare(b.name, "es");
        case "size_asc":
          return a.size_bytes - b.size_bytes || a.name.localeCompare(b.name, "es");
        case "default":
        default:
          if (a.is_dir !== b.is_dir) return a.is_dir ? -1 : 1;
          return a.name.localeCompare(b.name, "es");
      }
    });

  return (
    <main style={{ padding: "var(--space-5)", maxWidth: 1520, margin: "0 auto" }}>
      {/* Barra de sub-pestañas */}
      <section
        className="bento__card"
        style={{
          padding: "var(--space-4)",
          marginBottom: "var(--space-4)",
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 12,
        }}
      >
        <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          <button
            type="button"
            className={`term-btn ${tab === "partitions" ? "term-btn--primary" : ""}`}
            onClick={() => setTab("partitions")}
          >
            🗂️ Gestor de Particiones ({partData?.disks.length ?? 0} discos)
          </button>
          <button
            type="button"
            className={`term-btn ${tab === "discodrop" ? "term-btn--primary" : ""}`}
            onClick={() => setTab("discodrop")}
          >
            ⚡ DiscoDrop · Clonar a Portable
            {portableCount > 0 ? ` (${portableCount} USB)` : ""}
          </button>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <span className="term-badge term-badge--safe">
            PARTICIONES DEL SISTEMA PROTEGIDAS · UAC NATIVO
          </span>
          <button
            type="button"
            className="term-btn"
            onClick={() => {
              loadPartitions(true);
              loadCloneTargets();
            }}
          >
            ↻ Actualizar discos
          </button>
        </div>
      </section>

      {banner && (
        <div className="term-banner" role="status" style={{ marginBottom: 16 }}>
          {banner}
        </div>
      )}

      {/* ── PESTAÑA 1: GESTOR DE PARTICIONES ── */}
      {tab === "partitions" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
          {partLoading && !partData ? (
            <section className="bento__card" style={{ padding: "var(--space-5)" }}>
              <div className="bento__detail">Leyendo tabla de particiones de Windows…</div>
            </section>
          ) : (
            (partData?.disks ?? []).map((disk) => {
              const hasUnallocated = disk.unallocated_bytes >= 100 * 1024 * 1024;
              return (
                <section
                  key={disk.disk_number}
                  className="bento__card"
                  style={{ padding: "var(--space-5)" }}
                >
                  <div
                    style={{
                      display: "flex",
                      flexWrap: "wrap",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: 10,
                      marginBottom: 14,
                    }}
                  >
                    <div>
                      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                        <strong style={{ fontSize: 17 }}>
                          Disco #{disk.disk_number} · {disk.friendly_name}
                        </strong>
                        <span className="term-badge">{disk.bus_type}</span>
                        <span className="term-badge">{disk.partition_style}</span>
                        {disk.is_removable && (
                          <span className="term-badge term-badge--safe">
                            USB PORTABLE
                          </span>
                        )}
                        {disk.is_system && (
                          <span className="term-badge">DISCO DEL SISTEMA</span>
                        )}
                      </div>
                      <div className="bento__detail" style={{ marginTop: 4 }}>
                        Capacidad total: {formatGb(disk.size_bytes)} · Asignado:{" "}
                        {formatGb(disk.allocated_bytes)} · Sin asignar:{" "}
                        <strong>{formatGb(disk.unallocated_bytes)}</strong>
                      </div>
                    </div>
                  </div>

                  {/* Barra visual proporcional de particiones */}
                  <div
                    style={{
                      display: "flex",
                      width: "100%",
                      height: 46,
                      borderRadius: 12,
                      overflow: "hidden",
                      border: "1px solid var(--border-subtle, rgba(148,163,184,0.28))",
                      background: "rgba(15, 23, 42, 0.08)",
                      marginBottom: 16,
                      gap: 2,
                    }}
                  >
                    {disk.segments.map((seg, i) => {
                      const pct =
                        disk.size_bytes > 0
                          ? Math.max(4, (seg.size_bytes / disk.size_bytes) * 100)
                          : 10;
                      const isGap = seg.kind === "unallocated";
                      return (
                        <div
                          key={`${disk.disk_number}-${i}`}
                          title={`${seg.drive_letter ? `${seg.drive_letter}: ` : ""}${seg.label} (${formatGb(seg.size_bytes)})`}
                          style={{
                            flex: `${pct} 1 0%`,
                            minWidth: 46,
                            background: SEG_COLORS[seg.kind],
                            border: isGap
                              ? "1.5px dashed rgba(100,116,139,0.65)"
                              : "none",
                            color: isGap ? "var(--text-secondary)" : "#ffffff",
                            display: "flex",
                            flexDirection: "column",
                            alignItems: "center",
                            justifyContent: "center",
                            fontSize: 11,
                            fontWeight: 700,
                            padding: "0 6px",
                            overflow: "hidden",
                            whiteSpace: "nowrap",
                          }}
                        >
                          <span>
                            {seg.drive_letter
                              ? `${seg.drive_letter}:`
                              : isGap
                                ? "Libre"
                                : "🔒"}
                          </span>
                          <span style={{ fontSize: 10, opacity: 0.9 }}>
                            {formatGb(seg.size_bytes)}
                          </span>
                        </div>
                      );
                    })}
                  </div>

                  {/* Lista detallada con acciones seguras por partición */}
                  <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                    {disk.segments.map((seg, idx) => (
                      <div
                        key={`row-${disk.disk_number}-${idx}`}
                        style={{
                          padding: "12px 14px",
                          borderRadius: 12,
                          border:
                            seg.kind === "unallocated"
                              ? "1.5px dashed rgba(100,116,139,0.45)"
                              : "1px solid var(--border-subtle, rgba(148,163,184,0.22))",
                          display: "flex",
                          flexWrap: "wrap",
                          alignItems: "center",
                          justifyContent: "space-between",
                          gap: 12,
                        }}
                      >
                        <div>
                          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                            <strong>
                              {seg.drive_letter ? `${seg.drive_letter}: · ` : ""}
                              {seg.label}
                            </strong>
                            {seg.file_system && (
                              <span className="term-badge">{seg.file_system}</span>
                            )}
                            {seg.is_protected && (
                              <span className="term-badge">🔒 Protegida</span>
                            )}
                          </div>
                          <div className="bento__detail" style={{ marginTop: 3 }}>
                            Tamaño: <strong>{formatGb(seg.size_bytes)}</strong>
                            {seg.free_bytes !== null && seg.kind !== "unallocated"
                              ? ` · Libre: ${formatGb(seg.free_bytes)}`
                              : ""}
                            {" · Tipo: "}
                            {seg.type_name}
                          </div>
                          {seg.blocked_right_by && (
                            <div
                              style={{
                                marginTop: 6,
                                fontSize: 12,
                                color: "#d97706",
                                fontWeight: 600,
                              }}
                            >
                              ⚠ Espacio sin asignar no contiguo: «{seg.blocked_right_by}»
                              está en medio. Windows no mueve particiones activas en caliente
                              (para unir bloques no contiguos se requiere GParted Live / WinPE).
                            </div>
                          )}
                        </div>

                        {/* Controles por partición */}
                        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8 }}>
                          {seg.drive_letter && (
                            <button
                              type="button"
                              className="term-btn"
                              onClick={() => openInExplorer(`${seg.drive_letter}:\\`)}
                            >
                              Explorador →
                            </button>
                          )}

                          {seg.can_shrink && seg.drive_letter && (
                            <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                              <input
                                type="number"
                                min={1}
                                step={1}
                                value={shrinkInputs[seg.drive_letter] ?? "10"}
                                onChange={(e) =>
                                  setShrinkInputs((prev) => ({
                                    ...prev,
                                    [seg.drive_letter!]: e.target.value,
                                  }))
                                }
                                style={{
                                  width: 68,
                                  padding: "6px 8px",
                                  borderRadius: 8,
                                  border: "1px solid var(--border-subtle, #cbd5e1)",
                                  background: "var(--surface-1, transparent)",
                                  color: "inherit",
                                }}
                                aria-label={`GB a reducir en ${seg.drive_letter}`}
                              />
                              <button
                                type="button"
                                className="term-btn"
                                disabled={busyKey !== null}
                                onClick={() => handleShrink(seg)}
                              >
                                {busyKey === `shrink-${seg.drive_letter}`
                                  ? "Reduciendo…"
                                  : "Reducir (GB)"}
                              </button>
                            </div>
                          )}

                          {seg.can_extend_right && seg.drive_letter && (
                            <button
                              type="button"
                              className="term-btn term-btn--primary"
                              disabled={busyKey !== null}
                              onClick={() => handleExtend(seg)}
                            >
                              {busyKey === `extend-${seg.drive_letter}`
                                ? "Extendiendo…"
                                : "↔ Extender"}
                            </button>
                          )}

                          {seg.drive_letter &&
                            seg.kind === "data" &&
                            (partData?.available_letters.length ?? 0) > 0 && (
                              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                                <select
                                  value={
                                    letterInputs[seg.drive_letter] ??
                                    partData?.available_letters[0] ??
                                    ""
                                  }
                                  onChange={(e) =>
                                    setLetterInputs((prev) => ({
                                      ...prev,
                                      [seg.drive_letter!]: e.target.value,
                                    }))
                                  }
                                  style={{
                                    padding: "6px 8px",
                                    borderRadius: 8,
                                    border: "1px solid var(--border-subtle, #cbd5e1)",
                                    background: "var(--surface-1, transparent)",
                                    color: "inherit",
                                  }}
                                >
                                  {(partData?.available_letters ?? []).map((lt) => (
                                    <option key={lt} value={lt}>
                                      {lt}:
                                    </option>
                                  ))}
                                </select>
                                <button
                                  type="button"
                                  className="term-btn"
                                  disabled={busyKey !== null}
                                  onClick={() => handleChangeLetter(seg)}
                                >
                                  Cambiar letra
                                </button>
                              </div>
                            )}
                        </div>
                      </div>
                    ))}
                  </div>

                  {/* Creador de nueva partición si hay espacio sin asignar */}
                  {hasUnallocated && (
                    <div
                      style={{
                        marginTop: 14,
                        padding: "14px 16px",
                        borderRadius: 12,
                        background: "rgba(37, 99, 235, 0.08)",
                        border: "1px solid rgba(59, 130, 246, 0.35)",
                        display: "flex",
                        flexWrap: "wrap",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 10,
                      }}
                    >
                      <div>
                        <strong>
                          + Crear nueva partición en {formatGb(disk.unallocated_bytes)} sin asignar
                        </strong>
                        <div className="bento__detail">
                          Deja el tamaño vacío para usar todo el espacio libre disponible.
                        </div>
                      </div>
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
                        <input
                          type="text"
                          placeholder="Etiqueta (ej. Datos)"
                          value={createLabel[disk.disk_number] ?? "NuevoVolumen"}
                          onChange={(e) =>
                            setCreateLabel((prev) => ({
                              ...prev,
                              [disk.disk_number]: e.target.value,
                            }))
                          }
                          style={{
                            width: 150,
                            padding: "6px 10px",
                            borderRadius: 8,
                            border: "1px solid var(--border-subtle, #cbd5e1)",
                          }}
                        />
                        <input
                          type="number"
                          placeholder="Máx GB"
                          min={0.5}
                          step={1}
                          value={createSizeGb[disk.disk_number] ?? ""}
                          onChange={(e) =>
                            setCreateSizeGb((prev) => ({
                              ...prev,
                              [disk.disk_number]: e.target.value,
                            }))
                          }
                          style={{
                            width: 90,
                            padding: "6px 10px",
                            borderRadius: 8,
                            border: "1px solid var(--border-subtle, #cbd5e1)",
                          }}
                        />
                        <select
                          value={createFs[disk.disk_number] ?? "NTFS"}
                          onChange={(e) =>
                            setCreateFs((prev) => ({
                              ...prev,
                              [disk.disk_number]: e.target.value as "NTFS" | "exFAT",
                            }))
                          }
                          style={{
                            padding: "6px 10px",
                            borderRadius: 8,
                            border: "1px solid var(--border-subtle, #cbd5e1)",
                          }}
                        >
                          <option value="NTFS">NTFS (Windows)</option>
                          <option value="exFAT">exFAT (USB / Mac / Linux)</option>
                        </select>
                        <button
                          type="button"
                          className="term-btn term-btn--primary"
                          disabled={busyKey !== null}
                          onClick={() => handleCreatePartition(disk)}
                        >
                          {busyKey === `create-${disk.disk_number}`
                            ? "Creando…"
                            : "Crear partición"}
                        </button>
                      </div>
                    </div>
                  )}
                </section>
              );
            })
          )}
        </div>
      )}

      {/* ── PESTAÑA 2: DISCODROP · CLONAR A DISCO PORTABLE ── */}
      {tab === "discodrop" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
          {/* Barra superior de unidades estilo Centro de Control */}
          <section
            className="bento__card"
            style={{
              padding: "14px 20px",
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
            }}
          >
            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
              <span
                style={{
                  fontSize: 12,
                  fontWeight: 700,
                  letterSpacing: "0.06em",
                  color: "var(--color-text-secondary)",
                }}
              >
                EXPLORAR UNIDAD DE ORIGEN:
              </span>
              <div
                style={{
                  display: "inline-flex",
                  flexWrap: "wrap",
                  gap: 6,
                  padding: 4,
                  borderRadius: 12,
                  border: "1px solid var(--border-subtle, rgba(148,163,184,0.3))",
                }}
              >
                {cloneLoading && (cloneData?.volumes.length ?? 0) === 0 ? (
                  <span className="bento__detail" style={{ padding: "6px 12px" }}>
                    Detectando discos…
                  </span>
                ) : (
                  (cloneData?.volumes ?? []).map((v) => {
                    const active = browsePath.toUpperCase().startsWith(v.root.toUpperCase());
                    return (
                      <button
                        key={`bar-${v.drive}`}
                        type="button"
                        className={`term-btn ${active ? "term-btn--primary" : ""}`}
                        onClick={() => openBrowseDir(v.root)}
                      >
                        {v.is_removable ? "🔌 USB " : "💾 Disco "}
                        {v.drive} ({formatGb(v.free_bytes)} libres)
                      </button>
                    );
                  })
                )}
              </div>
            </div>

            <div style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
              {(cloneData?.volumes ?? []).map((v) => {
                const wholePicked = selectedPaths.includes(v.root);
                return (
                  <button
                    key={`whole-${v.drive}`}
                    type="button"
                    className={`term-btn ${wholePicked ? "term-btn--primary" : ""}`}
                    onClick={() => toggleSelectedPath(v.root)}
                    title={`Marcar toda la unidad ${v.drive} para clonar`}
                  >
                    {wholePicked ? `✓ Todo ${v.drive}` : `☑ Clonar todo ${v.drive}`}
                  </button>
                );
              })}
              {(cloneData?.quick_sources ?? []).map((q) => (
                <button
                  key={q.id}
                  type="button"
                  className={`term-btn ${browsePath === q.path ? "term-btn--primary" : ""}`}
                  onClick={() => openBrowseDir(q.path)}
                >
                  📁 {q.name}
                </button>
              ))}
            </div>
          </section>

          <section className="bento__card" style={{ padding: "var(--space-5)" }}>
            <div className="bento__label">
              1. MARCA LAS CARPETAS O ARCHIVOS QUE QUIERES PASAR / CLONAR
            </div>

            {/* Cabecera del explorador integrado */}
            <div
              style={{
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 10,
                marginTop: 10,
                marginBottom: 10,
                padding: "10px 12px",
                borderRadius: 10,
                background: "rgba(148, 163, 184, 0.08)",
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="term-btn"
                  disabled={!browseData?.parent_path}
                  onClick={() =>
                    browseData?.parent_path && openBrowseDir(browseData.parent_path)
                  }
                >
                  ⬆ Subir
                </button>
                <span style={{ fontFamily: "var(--font-mono)", fontSize: 13, fontWeight: 600 }}>
                  {browseData?.current_path || browsePath || "Elige una unidad arriba"}
                </span>
              </div>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                <input
                  type="search"
                  className="term-input"
                  style={{ width: 200 }}
                  placeholder="Filtrar carpeta o archivo…"
                  value={browseQuery}
                  onChange={(e) => setBrowseQuery(e.target.value)}
                  aria-label="Filtrar archivos y carpetas"
                />
                <select
                  className="glass-select"
                  value={browseType}
                  onChange={(e) =>
                    setBrowseType(e.target.value as "all" | "dirs" | "files")
                  }
                  aria-label="Tipo de elemento"
                >
                  <option value="all">Carpetas y archivos</option>
                  <option value="dirs">Solo carpetas</option>
                  <option value="files">Solo archivos</option>
                </select>
                <select
                  className="glass-select"
                  value={browseSort}
                  onChange={(e) =>
                    setBrowseSort(
                      e.target.value as
                        | "default"
                        | "name_asc"
                        | "name_desc"
                        | "size_desc"
                        | "size_asc",
                    )
                  }
                  aria-label="Ordenar elementos"
                >
                  <option value="default">Carpetas primero (A → Z)</option>
                  <option value="name_asc">Nombre: A → Z</option>
                  <option value="name_desc">Nombre: Z → A</option>
                  <option value="size_desc">Tamaño: mayor a menor</option>
                  <option value="size_asc">Tamaño: menor a mayor</option>
                </select>
                {browseData?.current_path && (
                  <button
                    type="button"
                    className={`term-btn ${selectedPaths.includes(browseData.current_path) ? "term-btn--primary" : ""}`}
                    onClick={() => toggleSelectedPath(browseData.current_path)}
                  >
                    {selectedPaths.includes(browseData.current_path)
                      ? "✓ Carpeta/Unidad entera marcada"
                      : "☑ Seleccionar esta carpeta/unidad entera"}
                  </button>
                )}
                {selectedPaths.length > 0 && (
                  <button
                    type="button"
                    className="term-btn"
                    onClick={() => setSelectedPaths([])}
                  >
                    Limpiar ({selectedPaths.length})
                  </button>
                )}
              </div>
            </div>

            {/* Lista visual con checkboxes para carpetas y archivos específicos */}
            <div
              style={{
                maxHeight: 280,
                overflowY: "auto",
                border: "1px solid var(--border-subtle, rgba(148,163,184,0.25))",
                borderRadius: 12,
                marginBottom: 16,
              }}
            >
              {browseLoading ? (
                <div className="bento__detail" style={{ padding: 16 }}>
                  Cargando carpetas y archivos…
                </div>
              ) : !browseData || filteredBrowseEntries.length === 0 ? (
                <div className="bento__detail" style={{ padding: 16 }}>
                  {browseQuery || browseType !== "all"
                    ? "Ninguna carpeta o archivo coincide con ese filtro."
                    : "No hay elementos visibles aquí."}
                </div>
              ) : (
                filteredBrowseEntries.map((entry) => {
                  const checked = selectedPaths.includes(entry.path);
                  return (
                    <div
                      key={entry.path}
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 10,
                        padding: "9px 14px",
                        borderBottom: "1px solid rgba(148,163,184,0.14)",
                        background: checked ? "rgba(37, 99, 235, 0.08)" : "transparent",
                      }}
                    >
                      <div style={{ display: "flex", alignItems: "center", gap: 10, minWidth: 0, flex: 1 }}>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleSelectedPath(entry.path)}
                          style={{ width: 17, height: 17, cursor: "pointer" }}
                        />
                        {entry.is_dir ? (
                          <button
                            type="button"
                            onClick={() => openBrowseDir(entry.path)}
                            style={{
                              background: "none",
                              border: "none",
                              color: "inherit",
                              cursor: "pointer",
                              fontWeight: 600,
                              fontSize: 14,
                              textAlign: "left",
                              padding: 0,
                            }}
                            title="Haz clic para entrar a esta carpeta"
                          >
                            📁 {entry.name} →
                          </button>
                        ) : (
                          <span
                            onClick={() => toggleSelectedPath(entry.path)}
                            style={{ cursor: "pointer", fontSize: 14 }}
                          >
                            📄 {entry.name}
                          </span>
                        )}
                      </div>
                      <span
                        className="bento__detail"
                        style={{ fontFamily: "var(--font-mono)", fontSize: 12, flexShrink: 0 }}
                      >
                        {entry.is_dir ? "Carpeta" : formatGb(entry.size_bytes)}
                      </span>
                    </div>
                  );
                })
              )}
            </div>

            {selectedPaths.length > 0 && (
              <div
                style={{
                  marginBottom: 18,
                  padding: "10px 14px",
                  borderRadius: 10,
                  background: "rgba(37, 99, 235, 0.08)",
                  border: "1px solid rgba(59, 130, 246, 0.3)",
                  fontSize: 13,
                }}
              >
                <strong>Seleccionados ({selectedPaths.length}):</strong>{" "}
                {selectedPaths.slice(0, 4).join("  ·  ")}
                {selectedPaths.length > 4
                  ? `  ·  +${selectedPaths.length - 4} más`
                  : ""}
              </div>
            )}

            {/* Paso 2: Destino */}
            <div style={{ marginBottom: 18 }}>
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  marginBottom: 8,
                }}
              >
                <span style={{ fontWeight: 700 }}>
                  2. Elige el disco destino (Portable USB o Disco Secundario)
                </span>
                <button
                  type="button"
                  className="term-btn"
                  onClick={loadCloneTargets}
                >
                  ↻ Detectar discos USB
                </button>
              </div>
              {cloneLoading ? (
                <div className="bento__detail">Buscando unidades disponibles…</div>
              ) : (
                <div
                  style={{
                    display: "grid",
                    gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))",
                    gap: 10,
                  }}
                >
                  {(cloneData?.volumes ?? []).map((v) => {
                    const selected = destRoot === v.root;
                    return (
                      <button
                        key={v.drive}
                        type="button"
                        onClick={() => setDestRoot(v.root)}
                        style={{
                          textAlign: "left",
                          padding: "12px 14px",
                          borderRadius: 12,
                          cursor: "pointer",
                          border: selected
                            ? "2px solid #2563eb"
                            : "1px solid var(--border-subtle, rgba(148,163,184,0.3))",
                          background: selected
                            ? "rgba(37, 99, 235, 0.1)"
                            : "transparent",
                          color: "inherit",
                        }}
                      >
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                          <strong>
                            {v.drive} · {v.label || "Volumen"}
                          </strong>
                          {v.is_removable && (
                            <span className="term-badge term-badge--safe">
                              USB PORTABLE
                            </span>
                          )}
                        </div>
                        <div className="bento__detail" style={{ marginTop: 4 }}>
                          Libre: <strong>{formatGb(v.free_bytes)}</strong> de{" "}
                          {formatGb(v.total_bytes)} · {v.file_system} ({v.bus_type})
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Paso 3: Modo + Nombre */}
            <div
              style={{
                display: "flex",
                flexWrap: "wrap",
                gap: 12,
                alignItems: "center",
                justifyContent: "space-between",
                paddingTop: 12,
                borderTop: "1px solid var(--border-subtle, rgba(148,163,184,0.2))",
              }}
            >
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
                <button
                  type="button"
                  className={`term-btn ${cloneMode === "mirror" ? "term-btn--primary" : ""}`}
                  onClick={() => setCloneMode("mirror")}
                >
                  🛡️ Clonar sin borrar origen (Espejo seguro)
                </button>
                <button
                  type="button"
                  className={`term-btn ${cloneMode === "move_verified" ? "term-btn--primary" : ""}`}
                  onClick={() => setCloneMode("move_verified")}
                >
                  📦 Mover y liberar espacio (verificado)
                </button>
                <input
                  type="text"
                  value={subfolderName}
                  onChange={(e) => setSubfolderName(e.target.value)}
                  placeholder="Nombre carpeta destino (opcional)"
                  style={{
                    width: 220,
                    padding: "8px 10px",
                    borderRadius: 8,
                    border: "1px solid var(--border-subtle, #cbd5e1)",
                  }}
                />
              </div>

              <button
                type="button"
                className="term-btn term-btn--primary"
                disabled={
                  busyKey !== null ||
                  activeJob?.status === "running" ||
                  selectedPaths.length === 0
                }
                onClick={handleStartClone}
              >
                {activeJob?.status === "running"
                  ? "⏳ Transfiriendo…"
                  : `⚡ Iniciar DiscoDrop (${selectedPaths.length})`}
              </button>
            </div>
          </section>

          {/* Tarjeta de progreso en vivo */}
          {activeJob && (
            <section className="bento__card" style={{ padding: "var(--space-5)" }}>
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  flexWrap: "wrap",
                  gap: 10,
                }}
              >
                <div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <strong>Estado de transferencia</strong>
                    <span
                      className={`term-badge ${
                        activeJob.status === "completed" ? "term-badge--safe" : ""
                      }`}
                    >
                      {activeJob.status.toUpperCase()}
                    </span>
                  </div>
                  <div className="bento__detail" style={{ marginTop: 4 }}>
                    {activeJob.message}
                  </div>
                  <div
                    className="bento__detail"
                    style={{ marginTop: 4, fontFamily: "var(--font-mono)", fontSize: 12 }}
                  >
                    Destino: {activeJob.destination_path}
                    {activeJob.current_item ? ` · Actual: ${activeJob.current_item}` : ""}
                  </div>
                </div>

                <div style={{ display: "flex", gap: 8 }}>
                  {activeJob.status === "running" && (
                    <button
                      type="button"
                      className="term-btn"
                      onClick={handleCancelClone}
                    >
                      ⏹ Detener
                    </button>
                  )}
                  <button
                    type="button"
                    className="term-btn term-btn--primary"
                    onClick={() => openInExplorer(activeJob.destination_path)}
                  >
                    📂 Abrir destino en Explorador
                  </button>
                </div>
              </div>
            </section>
          )}
        </div>
      )}
    </main>
  );
}
