# Mobile/PWA Verification Checklist

> Mandatory check for all mobile-specific tasks. On a browser tool timeout: follow up with a manual review with screenshots.

## 1. Viewport Verification

**Set the mobile viewport:**
- Width: 390px (iPhone 14 Pro)
- Height: 844px
- Device Pixel Ratio: 3

**Check:**
- [ ] Content fills the viewport without horizontal scroll
- [ ] No squashed content
- [ ] Touch targets at least 44x44px (Apple HIG)

**Screenshots:**
```
Browser → DevTools → Device Toolbar → iPhone 14 Pro
Or: agent-browser set viewport 390 844
```

---

## 2. Responsive Breakpoints

**MC Breakpoints (Tailwind):**
| Breakpoint | Min-Width | MobileNav | Desktop sidebar |
|------------|-----------|-----------|-----------------|
| `sm` | 640px | visible | hidden |
| `md` | 768px | visible | hidden |
| `lg` | 1024px | **hidden** | **visible** |
| `xl` | 1280px | hidden | visible |

**Code reference:**
```tsx
// MobileNav.tsx
className="lg:hidden"  // Visible up to 1024px

// AppShell.tsx
className="hidden lg:block"  // Desktop sidebar from 1024px
```

**Check:**
- [ ] MobileNav (hamburger) visible at < 1024px
- [ ] Desktop sidebar visible at >= 1024px
- [ ] No overlap at the breakpoint transition

---

## 3. PWA Manifest Check

**File:** `frontend/src/app/manifest.ts`

**Required fields:**
- [ ] `name`: "Mission Control"
- [ ] `short_name`: "MC"
- [ ] `display`: "standalone" (app-like)
- [ ] `orientation`: "portrait"
- [ ] `theme_color` + `background_color`: #0A0A0A
- [ ] `icons`: /icon.svg (or PNGs at 192x192, 512x512)

**Verification:**
```
DevTools → Application → Manifest
Or: curl http://localhost/manifest.webmanifest | jq
```

---

## 4. Service Worker Check

**File:** `frontend/public/sw.js`

**Features:**
- [ ] `install` handler with `skipWaiting()`
- [ ] `activate` handler with cache cleanup
- [ ] `fetch` handler with network-first + cache fallback
- [ ] Do NOT cache API calls/streams

**Verification:**
```
DevTools → Application → Service Workers
Check: "Activated and running"
```

---

## 5. Safe Area Support (iOS Notch)

**Code reference:**
```tsx
// MobileNav.tsx
top-[calc(env(safe-area-inset-top)+0.5rem)]
pb-[max(0.5rem,env(safe-area-inset-bottom))]
```

**Check:**
- [ ] Hamburger button positioned below the notch
- [ ] Bottom content not covered by the home indicator
- [ ] Works on iPhone X+ (notch) and iPhone SE (no notch)

---

## 6. Navigation Flow

**Mobile (< 1024px):**
- [ ] Hamburger button visible (top left)
- [ ] Drawer opens on tap
- [ ] Backdrop when the drawer is open
- [ ] Navigation links clickable
- [ ] Drawer closes on link click
- [ ] Drawer closes on backdrop tap
- [ ] Logout works

**Desktop (>= 1024px):**
- [ ] Sidebar permanently visible
- [ ] Hamburger button hidden
- [ ] WorkspaceSwitcher visible

---

## 7. Install Prompt (A2HS)

**Prerequisites:**
- [ ] Manifest present
- [ ] Service worker registered
- [ ] HTTPS (or localhost)
- [ ] At least 2 icons (Apple + standard)

**Verification:**
```
DevTools → Application → Manifest → "Add to home screen"
iOS Safari → Share → "Add to Home Screen"
```

---

## 8. Evidence Documentation

**For every mobile task:**

1. **Take screenshots:**
   ```
   Browser-Viewport: 390x844px
   agent-browser screenshot --full
   ```

2. **File name format:**
   ```
   /media/browser/{task-id}-mobile-{viewport}.jpg
   ```

3. **Document in the task comment:**
   ```
   **Evidence** —
   - Screenshot: /media/browser/xxx.jpg (390x844px)
   - Viewport: 390x844
   - Breakpoint tested: lg (1024px)
   - Safe-Area: iOS notch accounted for
   ```

---

## 9. Quick Reference

| What to check | Where | How |
|---------------|-----|-----|
| Viewport | Browser DevTools | 390x844px |
| Breakpoints | AppShell.tsx | lg:hidden / hidden lg:block |
| Safe-Area | MobileNav.tsx | env(safe-area-inset-*) |
| Manifest | /manifest.webmanifest | DevTools → Application |
| Service Worker | /sw.js | DevTools → Application |
| Install-Prompt | A2HS | iOS Safari Share |

---

## 10. Browser Tool Timeout Workaround

If the browser tool is not available:

1. **Manual verification:**
   - The developer opens DevTools manually
   - Screenshots with the device toolbar (iPhone 14 Pro)
   - Upload to `/media/browser/`

2. **Code review:**
   - Check breakpoint classes (`lg:hidden`)
   - Check safe-area CSS (`env(safe-area-inset-*)`)
   - Check manifest fields

3. **Document in the comment:**
   ```
   **Note** — Browser-Tool timeout. Code review done.
   Safe-Area: ✓ | Breakpoint: lg | Manifest: ✓
   ```

---

*Created: 2026-03-08 | Task: 40bcdf73-cb6f-4ce1-8500-4f5bd9f6b29c*