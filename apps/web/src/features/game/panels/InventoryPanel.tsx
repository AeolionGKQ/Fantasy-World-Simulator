import { useState, type FormEvent } from "react";
import { api, asApiError } from "../../../api";
import { Icon } from "../../../components/Icon";
import { Modal } from "../../../components/Modal";
import { playerProblemMessage } from "../../../playerCopy";
import type { InventoryProjection, NarrativeJob } from "../../../types";
import { isNarrativeJobActive } from "../helpers";
import { GameEmpty } from "./GameEmpty";
import { JobPanel } from "./JobPanel";

type InventoryItem = InventoryProjection["items"][number];

export function InventoryPanel({ inventory, saveId, stateVersion, locked, curationJob, onCurate, onDiscarded }: {
  inventory: InventoryProjection;
  saveId: string;
  stateVersion: number;
  /** A story job or a cleanup is running; the inventory cannot change under it. */
  locked: boolean;
  /** The inventory cleanup, while it runs. */
  curationJob: NarrativeJob | null;
  onCurate: () => void;
  onDiscarded: (name: string) => void;
}) {
  const [discarding, setDiscarding] = useState<InventoryItem | null>(null);
  const curating = Boolean(curationJob && isNarrativeJobActive(curationJob));
  return (
    <div className="projection-page">
      <header className="projection-header">
        <div><h2>背包</h2><p>共 {inventory.items.length} 种物品</p></div>
        <dl className="currency">
          <div><dt>金币</dt><dd>{inventory.currency.gold}</dd></div>
          <div><dt>银币</dt><dd>{inventory.currency.silver}</dd></div>
          <div><dt>铜币</dt><dd>{inventory.currency.copper}</dd></div>
        </dl>
      </header>
      <div className="inventory-actions">
        <p className="muted-copy">可以逐件丢弃，也可以让 GM 检查背包，丢弃已经用完、过时或明显无用的物品；拿不准的物品会保留。</p>
        <button className="secondary-button" type="button" disabled={locked || !inventory.items.length} onClick={onCurate}>
          {curating ? "正在整理背包…" : "整理背包"}
        </button>
      </div>
      {curationJob && curating && <JobPanel job={curationJob} onCancel={() => undefined} cancellable={false} />}
      {inventory.items.length ? (
        <ul className="inventory-list">
          {inventory.items.map((item) => (
            <li key={item.id}>
              <div>
                <strong>{item.name}</strong>
                {item.equipped && <span className="equipped-mark">已装备</span>}
                <p>{item.description}</p>
                <small>来源：{item.source}</small>
              </div>
              <div className="item-side">
                <div className="item-data"><strong>× {item.quantity}</strong><span>战力 {item.power >= 0 ? "+" : ""}{item.power}</span></div>
                <button className="icon-button small danger-text item-discard" type="button" disabled={locked}
                  title={locked ? "剧情生成或整理期间不能丢弃物品" : "丢弃这件物品"} aria-label={`丢弃${item.name}`}
                  onClick={() => setDiscarding(item)}><Icon name="trash" /></button>
              </div>
            </li>
          ))}
        </ul>
      ) : <GameEmpty title="背包尚空" icon="bag">冒险中获得的物品会列在这里。你持有的金币、银币和铜币显示在上方。</GameEmpty>}
      {discarding && (
        <DiscardItemModal saveId={saveId} stateVersion={stateVersion} item={discarding}
          onClose={() => setDiscarding(null)}
          onDiscarded={() => { const name = discarding.name; setDiscarding(null); onDiscarded(name); }} />
      )}
    </div>
  );
}

function DiscardItemModal({ saveId, stateVersion, item, onClose, onDiscarded }: {
  saveId: string; stateVersion: number; item: InventoryItem; onClose: () => void; onDiscarded: () => void;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true);
    try {
      await api.discardItem(saveId, item.id, stateVersion, crypto.randomUUID());
      onDiscarded();
    } catch (reason) {
      setError(playerProblemMessage(asApiError(reason).problem));
      setBusy(false);
    }
  };
  return (
    <Modal title="丢弃物品" onClose={onClose} labelledBy="discard-item-title">
      <form onSubmit={(event) => void submit(event)}>
        <div className="danger-callout"><strong>丢弃后无法恢复</strong><p>“{item.name}”{item.quantity > 1 ? `（共 ${item.quantity} 个）` : ""}会从背包中移除{item.equipped ? "，并不再装备" : ""}。重塑命运也不会把它找回来。</p></div>
        {error && <p className="field-error">{error}</p>}
        <div className="modal-actions">
          <button className="secondary-button" type="button" data-modal-close>保留</button>
          <button className="danger-button" data-autofocus disabled={busy}>{busy ? "正在丢弃…" : "丢弃"}</button>
        </div>
      </form>
    </Modal>
  );
}
