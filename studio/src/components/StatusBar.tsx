import { type ConnectionStatus, hasControl, useCore } from "../api/core";
import { useDescription } from "../api/useDescription";
import type { MachineState } from "../api/types";
import { describeClient, formatAxis } from "../format";

const CONNECTION_LABEL: Record<ConnectionStatus, string> = {
  connecting: "Connecting",
  open: "Connected",
  reconnecting: "Reconnecting",
  unauthorized: "Token required",
};

/** "90%, Z 70%" when any axis runs below full speed; empty at full speed. */
function slowText(machine: MachineState): string {
  const axes = machine.axis_speed_scale ?? {};
  const others = Object.entries(axes).filter(([, scale]) => scale !== machine.speed_scale);
  if (machine.speed_scale >= 1 && others.every(([, scale]) => scale >= 1)) return "";
  const percent = (scale: number) => `${Math.round(scale * 100)}%`;
  return [
    percent(machine.speed_scale),
    ...others.map(([axis, scale]) => `${axis} ${percent(scale)}`),
  ].join(", ");
}

export function StatusBar() {
  const core = useCore();
  const { status, machine, presence, lease, serverVersion } = core;
  const control = hasControl(core)
    ? "you"
    : lease?.holder
      ? describeClient(lease.holder)
      : "no one";
  const live = status === "open" && machine !== undefined;
  // A nozzle's rotation axis is shown by the nozzle's name (N1, not A).
  const description = useDescription();
  const nozzleOf = new Map(description?.nozzles.map((n) => [n.rotation_axis, n.id]) ?? []);

  return (
    <footer className="statusbar">
      <span className="status-item">
        <span className={`dot dot-${status === "open" ? "ok" : "warn"}`} aria-hidden />
        {CONNECTION_LABEL[status]}
      </span>
      {live && (
        <>
          <span className="status-item">
            Motion{" "}
            <strong className={machine.motion_enabled ? "text-ok" : "text-muted"}>
              {machine.motion_enabled ? "enabled" : "disabled"}
            </strong>
          </span>
          <span className="status-item">{machine.homed ? "Homed" : "Not homed"}</span>
          <span className="status-item">
            Control <strong className={hasControl(core) ? "text-ok" : undefined}>{control}</strong>
          </span>
          {machine.estop && <span className="status-item badge-danger">E-STOP LATCHED</span>}
          {machine.paused && <span className="status-item badge-warn">PAUSED</span>}
          {machine.driver === "simulator" && (
            <span
              className="status-item badge-warn"
              title={
                "This core runs the built-in simulator, not a real machine. To run your " +
                "machine, start picnicd with -c and a config whose [machine] driver is marlin."
              }
            >
              Simulator
            </span>
          )}
          {slowText(machine) && (
            <span
              className="status-item badge-warn"
              title="Moves run at this fraction of full speed (the config's speed_scale, and any axis's own)"
            >
              Slow {slowText(machine)}
            </span>
          )}
          <span className="status-item mono">
            {machine.axes.map((axis) => (
              <span key={axis} className="status-axis">
                {nozzleOf.get(axis) ?? axis} {formatAxis(axis, machine.position[axis])}
              </span>
            ))}
          </span>
        </>
      )}
      <span className="spacer" />
      {presence && (
        <span className="status-item text-muted">
          {presence.clients} {presence.clients === 1 ? "client" : "clients"}
        </span>
      )}
      <span className="status-item text-muted">
        {serverVersion ? `Core ${serverVersion}` : "Core —"} ·{" "}
        {machine?.firmware ?? machine?.driver ?? "no driver"}
      </span>
    </footer>
  );
}
