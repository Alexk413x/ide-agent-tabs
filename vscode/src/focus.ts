export class FocusTracker {
  private lastFocusedAt = 0;

  constructor(private readonly now: () => number = Date.now) {}

  update(focused: boolean): void {
    if (focused) this.lastFocusedAt = this.now();
  }

  get at(): number {
    return this.lastFocusedAt;
  }
}
