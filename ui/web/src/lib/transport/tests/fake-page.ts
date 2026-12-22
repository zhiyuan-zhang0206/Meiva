// meiva:note
// A page whose visibility and focus the test flips by hand.
export class FakePage extends EventTarget {
  visibilityState: DocumentVisibilityState = "visible";
  readonly defaultView = new EventTarget();
  private focused = true;

  hasFocus(): boolean { return this.focused; }

  focus(focused: boolean): void {
    this.focused = focused;
    this.defaultView.dispatchEvent(new Event(focused ? "focus" : "blur"));
  }

  show(visible: boolean): void {
    this.visibilityState = visible ? "visible" : "hidden";
    this.dispatchEvent(new Event("visibilitychange"));
  }
}
