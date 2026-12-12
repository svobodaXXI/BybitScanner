import { Component, lazy, Suspense, type ComponentProps, type ReactNode } from "react";
import type { DiaryOverlay } from "./DiaryOverlay";
import { shieldPopupClickInteraction, shieldPopupPointerInteraction } from "../interactions/popupInteractionBoundary";

// A trading workspace must not download closed-trade statistics until asked.
const DeferredDiary = lazy(() => import("./DiaryOverlay").then(module => ({ default: module.DiaryOverlay })));
type Props = ComponentProps<typeof DiaryOverlay>;

function DiaryLoading({ onClose, failed = false }: { onClose: () => void; failed?: boolean }) {
  return (
    <div className="paper-close-confirm-backdrop" role="presentation"
      onPointerDown={shieldPopupPointerInteraction} onClick={shieldPopupClickInteraction}>
      <section className="paper-close-confirm" role="dialog" aria-modal="true" aria-label="Статистика">
        <p role={failed ? "alert" : "status"}>{failed ? "Статистика не загрузилась. Обновите приложение и попробуйте снова." : "Загрузка статистики…"}</p>
        <button type="button" onClick={onClose}>Закрыть</button>
      </section>
    </div>
  );
}

class DiaryLoadBoundary extends Component<{ children: ReactNode; onClose: () => void }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <DiaryLoading failed onClose={this.props.onClose} /> : this.props.children;
  }
}

export function LazyDiaryOverlay(props: Props) {
  return (
    <DiaryLoadBoundary onClose={props.onClose}>
      <Suspense fallback={<DiaryLoading onClose={props.onClose} />}>
        <DeferredDiary {...props} />
      </Suspense>
    </DiaryLoadBoundary>
  );
}
