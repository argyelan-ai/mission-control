/**
 * Runs in <head> before the first paint (app/layout.tsx), like the theme
 * script. It measures whether this system draws classic scrollbars that take
 * room (Windows, Linux, macOS with "always show" or a mouse attached) and
 * then sets `data-scrollbars="classic"` on <html>.
 *
 * Why: styling `::-webkit-scrollbar` switches Chrome and Safari on macOS from
 * the overlay bars (0 px, fade out on their own — already thin and quiet) to
 * classic bars that reserve 10 px in every scroller. So globals.css styles
 * the WebKit bars only under `[data-scrollbars="classic"]`; overlay systems
 * keep their native bars. The probe is measured before the attribute exists,
 * so it always sees the system's own bar.
 */
export const SCROLLBAR_INIT_SCRIPT = `(function(){try{var d=document.documentElement,p=document.createElement("div");p.style.cssText="position:absolute;top:-9999px;width:100px;height:100px;overflow:scroll;visibility:hidden";d.appendChild(p);var w=p.offsetWidth-p.clientWidth;d.removeChild(p);if(w>0)d.setAttribute("data-scrollbars","classic");}catch(_){}})();`;
