// Shared state and the actions every module can call (app.js fills in the functions).
export const app = {
  meta: null,        // /api/meta
  method: null,      // /api/method (settings quoted in explanations)
  rules: null,       // /api/rules
  freshness: null,   // /api/freshness
  catalogue: null,   // /api/imagery
  // filled by app.js
  openAlert: null,      // (id) -> opens a tab + the panel
  openBuilding: null,   // (id)
  openSite: null,       // (id)
  openTicket: null,     // (id)
  openCompare: null,    // ()
  refreshBadge: null,   // ()
  closeActive: null,    // ()
  showScreen: null,     // (name)
  setTabLabel: null,    // (kind, id, label)
};
