import { gsap } from "gsap";

/** 仅控制弹层的合成属性；关闭回调由组件管理，避免切换编辑时重复触发。 */
export function animateSearch(element: HTMLDialogElement, finish: () => void) {
  const duration =
    parseFloat(
      getComputedStyle(element).getPropertyValue("--search-duration"),
    ) / 1000;
  const tween = gsap.fromTo(
    element,
    { opacity: 0, y: -8 },
    {
      opacity: 1,
      y: 0,
      duration,
      ease: "power2.out",
      onReverseComplete: finish,
    },
  );
  return {
    exit() {
      if (tween.progress() === 0) finish();
      else tween.reverse();
    },
    dispose() {
      tween.revert();
    },
  };
}
