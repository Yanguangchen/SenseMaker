// Loaded into the remote browser of SenseMaker's TikTok sign-in window. A zoom level saved in the
// browser profile makes TikTok lay its pages out in a sliver of the window, hiding the sign-in fields,
// and Chrome's remote control has no command that resets it. This puts each tab back to 100% as it
// loads and whenever its zoom changes, and Chrome keeps that in the profile.
const reset = tabId => chrome.tabs.getZoom(tabId)
  .then(zoom => { if (Math.abs(zoom - 1) > 0.001) return chrome.tabs.setZoom(tabId, 1); })
  .catch(() => {});  // Some pages, such as Chrome's own, cannot be zoomed.

chrome.tabs.onZoomChange.addListener(change => {
  if (Math.abs(change.newZoomFactor - 1) > 0.001) reset(change.tabId);
});
chrome.tabs.onUpdated.addListener((tabId, change) => { if (change.status) reset(tabId); });
chrome.tabs.onCreated.addListener(tab => reset(tab.id));
chrome.tabs.query({}).then(tabs => tabs.forEach(tab => reset(tab.id)));
