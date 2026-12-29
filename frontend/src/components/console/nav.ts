/** Moving between console screens. Ids are the display ids ("m7", "P-3001"). */

export type Screen = "fleet" | "module" | "proposal" | "dlq" | "onboard" | "archived" | "cost";

export interface Nav {
  go: (screen: "fleet" | "dlq" | "cost") => void;
  openModule: (id: string) => void;
  openProposal: (id: string) => void;
  openOnboard: () => void;
  openArchived: () => void;
  openSettings: () => void;
  /** Start this screen over, as if it had just been opened. */
  again: () => void;
}
