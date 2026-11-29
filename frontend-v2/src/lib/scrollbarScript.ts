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
 *
 * On those systems it also marks a scroller with `data-scrolling` while it
 * scrolls (cleared 900 ms after the last scroll event): Chromium does not
 * repaint a custom thumb when only the scroller's `:hover` changes, but it
 * does on an attribute change — so the thumb reliably shows while scrolling
 * (wheel, keyboard, touchpad). One passive capture listener, one attribute
 * write per scroll burst.
 */
export const SCROLLBAR_INIT_SCRIPT = `(function(){try{var d=document.documentElement,p=document.createElement("div");p.style.cssText="position:absolute;top:-9999px;width:100px;height:100px;overflow:scroll;visibility:hidden";d.appendChild(p);var w=p.offsetWidth-p.clientWidth;d.removeChild(p);if(w>0){d.setAttribute("data-scrollbars","classic");var T=new WeakMap();document.addEventListener("scroll",function(e){var el=e.target===document?d:e.target;if(!el||!el.setAttribute)return;if(!el.hasAttribute("data-scrolling"))el.setAttribute("data-scrolling","");clearTimeout(T.get(el));T.set(el,setTimeout(function(){el.removeAttribute("data-scrolling");},900));},{capture:true,passive:true});}}catch(_){}})();`;
