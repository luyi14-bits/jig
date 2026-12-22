// SPDX-License-Identifier: LicenseRef-MITNC-1.0
const paths = {
  shield: "M12 2 3.5 5.5v6c0 5 4.8 8.8 8.5 10.5 3.7-1.7 8.5-5.5 8.5-10.5v-6z M8 12l2.5 2.5L16 9",
  inbox: "M3 12 6 4h12l3 8v7H3zM3 12h5l1 3h6l1-3h5",
  flow: "M3 3h6v6H3z M15 15h6v6h-6z M9 6h6a3 3 0 0 1 3 3v6 M6 9v6a3 3 0 0 0 3 3h6",
  book: "M5 3h14v18H5zM9 8h6m-6 4h6m-6 4h4",
  roles: "M16 20v-2a5 5 0 0 0-5-5H8a5 5 0 0 0-5 5v2M13 7a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0M17 4a3.5 3.5 0 0 1 0 6.5m1 3a5 5 0 0 1 3 5v1.5",
  settings: "M4 7h6m4 0h6M4 17h10m4 0h2M14 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0m4 10a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
  refresh: "M20 5v5h-5M4 19v-5h5M4 10a8 8 0 0 1 15-2l1 2M4 14l1 2a8 8 0 0 0 15-2",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  folder: "M2 6h8l2 2h10v12H2zM2 6V4h7l2 2",
  tick: "m5 12 4 4 10-10",
  cross: "M6 6l12 12M18 6 6 18",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
  list: "M9 6h11m-11 6h11m-11 6h11M4 6h.1M4 12h.1M4 18h.1",
  file: "M5 3h9l5 5v13H5zM14 3v6h5M9 13h6m-6 4h4",
  edit: "M4 20h4L20 8l-4-4L4 16zM13 7l4 4",
  terminal: "M3 4h18v16H3zM7 9l3 3-3 3m6 0h4",
};
export type Glyph = keyof typeof paths;
export function Icon({ name, size = 18 }: { name: Glyph; size?: number }) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
    <path d={paths[name]} />
  </svg>;
}

export function Mark() {
  return <svg width="36" height="40" viewBox="0 0 36 40" aria-hidden="true">
    <path d="M18 1 34 7v12c0 9-8 16-16 20C10 35 2 28 2 19V7Z" fill="#55ddc6" />
    <path d="M9 12h8v4H9zm10 0h8v4h-8zM9 18h4v4H9zm6 0h12v4H15zm-4 6h8v4h-5zm10 0h5l-5 5z" fill="#142a3c" />
  </svg>;
}
