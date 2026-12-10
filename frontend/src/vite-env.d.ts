/// <reference types="vite/client" />

// Static asset imports. Vite resolves these to URL strings at build time, and
// TypeScript needs the module declarations to typecheck them.
declare module "*.svg" {
  const src: string;
  export default src;
}
declare module "*.png" {
  const src: string;
  export default src;
}
