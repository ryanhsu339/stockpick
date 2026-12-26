// Global "jump to search" shortcut for the sidebar's cross-tracker search
// box (see global-search-input in dash_app.py) -- Cmd+K on Mac, Ctrl+K
// elsewhere, from anywhere on the page, matching the "⌘K" hint already
// shown next to the box. A plain assets/*.js file (not a clientside
// callback) since there's no natural Dash Input to hang a page-wide
// keydown listener off of -- Dash auto-loads and runs this once on load,
// the same way it does assets/custom.css.
document.addEventListener("keydown", function (e) {
    const isMac = navigator.platform.toUpperCase().indexOf("MAC") >= 0;
    const modifierHeld = isMac ? e.metaKey : e.ctrlKey;
    if (!modifierHeld || e.key.toLowerCase() !== "k") {
        return;
    }
    const input = document.getElementById("global-search-input");
    if (!input) {
        return;
    }
    e.preventDefault();
    input.focus();
    input.select();
});

// Ticker/manager/global-search typeahead dropdowns are shown purely via a
// CSS ":focus-within" rule on their wrapper (see custom.css) -- tapping a
// suggestion button on mobile blurs the search input first (on touchstart),
// which flips :focus-within false and hides the dropdown with display:none
// *before* the browser gets to fire the actual "click" on the button, so
// Dash's n_clicks callback never sees the tap (a keyboard Enter still
// works since that goes through n_submit, not this click path). Calling
// preventDefault() on mousedown for anything inside these dropdowns stops
// the browser's default focus-shift there, so the input never blurs, the
// dropdown never disappears mid-tap, and the click that follows on
// mouseup/touchend still fires and reaches Dash normally.
document.addEventListener("mousedown", function (e) {
    if (e.target.closest("#company-suggestions, #company-suggestions-2, #manager-suggestions, #global-search-suggestions, #pf-add-suggestions, #pf-watch-suggestions")) {
        e.preventDefault();
    }
});

// The mousedown fix above deliberately keeps the search input focused
// through a suggestion tap (that's what makes the tap register at all --
// see above), but that means the input is still focused once the pick is
// made, so on mobile the on-screen keyboard just sits there over half
// the page instead of dismissing like it would after a normal selection.
// Blurring on the following click (selection is already committed to
// Dash by then) closes it; harmless on desktop, which has no on-screen
// keyboard to dismiss in the first place.
document.addEventListener("click", function (e) {
    if (e.target.closest("#company-suggestions, #company-suggestions-2, #manager-suggestions, #global-search-suggestions, #pf-add-suggestions, #pf-watch-suggestions")) {
        if (document.activeElement && document.activeElement.blur) {
            document.activeElement.blur();
        }
    }
});

// Mobile only: tapping into a search box clears whatever ticker/manager
// is already in it, so typing a new one doesn't mean backspacing the old
// one first. Desktop leaves this alone (its own mouse-driven workflow --
// click, select-all, or just backspace -- is already fine without it).
// Setting el.value directly wouldn't be picked up by React (these are
// React-controlled inputs, tracked via its own synthetic value setter,
// not the raw DOM property) -- going through the native setter and then
// dispatching a real "input" event is the standard workaround, and also
// what makes Dash's own value-changed wiring (the ticker suggestions
// dropdown, in particular) see the clear too, same as if the user had
// selected-all-and-deleted it themselves.
document.addEventListener("focusin", function (e) {
    if (window.innerWidth > 768) return;
    const id = e.target.id;
    if (id !== "company-input" && id !== "company-input-2" && id !== "manager-input" && id !== "global-search-input") {
        return;
    }
    if (!e.target.value) return;
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
    setter.call(e.target, "");
    e.target.dispatchEvent(new Event("input", {bubbles: true}));
});

// Price chart scrub (mobile only, see fixedrange in dash_app.py's
// build_price_figure/build_compare_price_figure): a touch-drag across the
// chart is meant to slide the hover crosshair along and update the big
// price/change readout above it, never pan or zoom -- fixedrange already
// blocks any actual range change, but Plotly's own drag-capture rect
// (".nsewdrag", covering the whole plot area, there to catch pan/zoom/
// select drags) suppresses hover redraws for as long as the mouse/finger
// stays down on it, no matter what dragmode is set to or whether the
// axis is fixed -- even a hover triggered manually via Plotly.Fx.hover()
// while pressed gets swallowed. A finger-drag therefore produced nothing
// at all: no pan (expected, and still true below), but also no
// hover/spike update (not expected). custom.css sets pointer-events:none
// on that rect for these mobile figures so presses never reach it in the
// first place, and this drives Plotly's hover manually instead on every
// move while a press is held, gated on the axis's own fixedrange flag so
// it only ever activates for these mobile figures, never desktop (which
// keeps native zoom-drag + hover exactly as before, .nsewdrag included).
//
// The big price/change readout is updated the same way, reading straight
// out of the figure's own "Price" trace data (see build_price_figure) at
// the hovered index, rather than round-tripping through Dash's hoverData
// prop -- Plotly.Fx.hover()'s manual/programmatic path updates the
// on-chart spike/tooltip directly but doesn't reliably emit the
// "plotly_hover" event Dash listens for, so hoverData never actually
// updates when driven this way. The header's pre-drag text is captured
// once per gesture and restored on release, so it snaps back to the real
// latest price/change (not just whatever was last hovered) once you let
// go, matching Robinhood/Apple Stocks-style scrubbing.
//
// The live-price pulse dot (_pulse_halo/_pulse_dot, normally pinned to
// the latest point -- see build_price_figure) is meant to follow the
// scrub the same way, but it's a regular Plotly trace marker, rendered
// in a layer that paints BEFORE (so, behind) the spike line's own layer
// -- Plotly always draws the crosshair spike on top of the data traces,
// and unlike a dcc.Graph's hoverData prop there's no supported way to
// change that per-trace paint order. Moving the marker's own SVG element
// later in the DOM (to paint after the spike) was tried and rejected: it
// sits in a nested, transformed coordinate group, and re-parenting it
// shifted its visual position instead of just its paint order. A plain
// HTML div overlaid on top of the whole chart sidesteps the problem
// entirely -- it paints after the SVG by construction, so it's always in
// front of the spike regardless of Plotly's own internal layering.
// Native markers are hidden (opacity 0) for the duration of the scrub so
// there's only ever one visible dot, and restored on release; the
// overlay reuses their existing border color (the period's up/down
// color, fixed for the whole chart, not scrub-point-relative) rather
// than recomputing it.
(function () {
    let activeGd = null;
    let restore = null; // {price, change, color, pulse: {x, y}} captured at gesture start
    let overlayDot = null;

    function pulseTraceIndices(gd) {
        const indices = [];
        for (let i = 0; i < gd._fullData.length; i++) {
            const name = gd._fullData[i].name || "";
            if (name === "_pulse_halo" || name === "_pulse_dot") indices.push(i);
        }
        return indices;
    }

    function setPulseOpacity(gd, indices, opacity) {
        if (!indices.length) return;
        Plotly.restyle(gd, {"marker.opacity": indices.map(() => opacity)}, indices);
    }

    function ensureOverlayDot(gd) {
        if (overlayDot && overlayDot.isConnected && overlayDot.parentNode === gd) return overlayDot;
        overlayDot = document.createElement("div");
        overlayDot.style.position = "absolute";
        overlayDot.style.width = "8px";
        overlayDot.style.height = "8px";
        overlayDot.style.borderRadius = "50%";
        overlayDot.style.pointerEvents = "none";
        overlayDot.style.zIndex = "5";
        overlayDot.style.transform = "translate(-50%, -50%)";
        overlayDot.style.display = "none";
        if (getComputedStyle(gd).position === "static") {
            gd.style.position = "relative";
        }
        gd.appendChild(overlayDot);
        return overlayDot;
    }

    function showOverlayDot(gd, dataX, dataY) {
        const dot = ensureOverlayDot(gd);
        const xaxis = gd._fullLayout.xaxis, yaxis = gd._fullLayout.yaxis, size = gd._fullLayout._size;
        let xPx, yPx;
        try {
            xPx = size.l + xaxis.d2p(dataX);
            yPx = size.t + yaxis.d2p(dataY);
        } catch (e) {
            return;
        }
        const dotIndices = [];
        for (let i = 0; i < gd._fullData.length; i++) {
            if (gd._fullData[i].name === "_pulse_dot") dotIndices.push(i);
        }
        const dotTrace = dotIndices.length ? gd._fullData[dotIndices[0]] : null;
        const borderColor = dotTrace && dotTrace.marker && dotTrace.marker.line ? dotTrace.marker.line.color : "var(--accent)";
        const fillColor = dotTrace && dotTrace.marker ? dotTrace.marker.color : "#fff";
        dot.style.left = xPx + "px";
        dot.style.top = yPx + "px";
        dot.style.backgroundColor = fillColor;
        dot.style.border = "1.5px solid " + borderColor;
        dot.style.display = "block";
    }

    function hideOverlayDot() {
        if (overlayDot) overlayDot.style.display = "none";
    }

    function movePulseDot(gd, x, y) {
        const indices = pulseTraceIndices(gd);
        if (!indices.length) return;
        Plotly.restyle(gd, {x: indices.map(() => [x]), y: indices.map(() => [y])}, indices);
    }

    // A server-driven figure refresh (the 15s price-chart-refresh
    // interval, a theme switch, a range/ticker change, ...) replaces the
    // whole figure via Plotly.react -- which resets marker.opacity back
    // to its server-side default (visible) on the fresh trace instances,
    // undoing the opacity:0 that start() applied to the traces it
    // replaced. Nothing else re-hides it for the rest of the gesture (a
    // plain finger-move only repositions the overlay dot, see scrubTo),
    // so the native latest-price dot would sit visible at the right edge
    // -- a second dot -- for however much of the drag is left. Hooking
    // Plotly's own "afterplot" event, which fires after every such
    // redraw, closes that gap immediately rather than waiting on the
    // next price-pulse-interval tick (which skips entirely while
    // __chartScrubbing, see dash_app.py, instead of re-asserting hidden).
    function ensureAfterplotHook(gd) {
        if (gd.__scrubAfterplotHooked) return;
        gd.__scrubAfterplotHooked = true;
        // Plotly.restyle() -- the very call this handler makes -- itself
        // fires "afterplot" synchronously, so without a hard reentrancy
        // lock this recurses into itself indefinitely (confirmed: an
        // opacity-state check alone wasn't enough to break the loop,
        // hit "Maximum call stack size exceeded" in testing). A plain
        // boolean, true only for the duration of our own restyle call,
        // makes the nested re-entry a same-tick no-op instead.
        let restyling = false;
        gd.on("plotly_afterplot", function () {
            if (restyling || !window.__chartScrubbing) return;
            const indices = pulseTraceIndices(gd);
            if (!indices.length) return;
            restyling = true;
            setPulseOpacity(gd, indices, 0);
            restyling = false;
        });
    }

    function plotDivFor(target) {
        const container = target && target.closest && target.closest("#price-chart");
        return container ? container.querySelector(".js-plotly-plot") : null;
    }

    function isScrubbable(gd) {
        return !!(gd && gd._fullLayout && gd._fullData && gd.layout && gd.layout.xaxis && gd.layout.xaxis.fixedrange);
    }

    // First trace that isn't one of the single-point "_pulse_*" live-dot
    // markers (see build_price_figure) -- its x-array is what every other
    // trace in the figure shares, used below to find the nearest point to
    // the pointer. "x unified" hovermode then pulls in every other
    // trace's own value at that x automatically, exactly like a normal
    // hover does, so it doesn't matter here which real trace is picked
    // for driving Plotly's own hover visuals. Reads from gd._fullData
    // (Plotly's fully processed traces), not gd.data (the raw figure as
    // passed in) -- past some size threshold Plotly.py itself encodes a
    // numeric array as {dtype, bdata} (a packed/base64 form) rather than
    // a plain array, and gd.data keeps whatever was passed in verbatim;
    // _fullData is always the decoded, indexable version.
    function anchorCurveIndex(gd) {
        for (let i = 0; i < gd._fullData.length; i++) {
            if ((gd._fullData[i].name || "").indexOf("_pulse") !== 0) return i;
        }
        return -1;
    }

    function nearestPointIndex(xs, targetMs) {
        let lo = 0, hi = xs.length - 1;
        while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (new Date(xs[mid]).getTime() < targetMs) lo = mid + 1; else hi = mid;
        }
        if (lo > 0) {
            const dLo = Math.abs(new Date(xs[lo - 1]).getTime() - targetMs);
            const dHi = Math.abs(new Date(xs[lo]).getTime() - targetMs);
            return dLo <= dHi ? lo - 1 : lo;
        }
        return lo;
    }

    function indexForClientX(gd, curveIdx, clientX) {
        const xs = gd._fullData[curveIdx].x;
        if (!xs || !xs.length) return null;
        const size = gd._fullLayout._size;
        const rect = gd.getBoundingClientRect();
        let relPx = clientX - rect.left - size.l;
        relPx = Math.max(0, Math.min(size.w, relPx));
        try {
            const d = gd._fullLayout.xaxis.p2d(relPx);
            const targetMs = d instanceof Date ? d.getTime() : new Date(d).getTime();
            return isNaN(targetMs) ? Math.round((relPx / size.w) * (xs.length - 1))
                                    : nearestPointIndex(xs, targetMs);
        } catch (e) {
            return Math.round((relPx / size.w) * (xs.length - 1));
        }
    }

    function setHeader(priceText, changeText, color) {
        const priceEl = document.getElementById("stock-header-price");
        const changeEl = document.getElementById("stock-header-change");
        if (priceEl) priceEl.textContent = priceText;
        if (changeEl) {
            changeEl.textContent = changeText;
            changeEl.style.color = color;
        }
    }

    function scrubTo(gd, clientX) {
        if (!isScrubbable(gd)) return false;
        const anchorIdx = anchorCurveIndex(gd);
        if (anchorIdx === -1) return false;
        const idx = indexForClientX(gd, anchorIdx, clientX);
        if (idx === null) return false;

        Plotly.Fx.hover(gd, [{curveNumber: anchorIdx, pointNumber: idx}], "xy");

        // Only the single-stock $ chart has a "Price" trace and a big
        // price header (+ live-price pulse dot) to update -- Compare
        // mode's % overlay chart still gets its spike-line scrub above,
        // just not these.
        let priceIdx = -1;
        for (let i = 0; i < gd._fullData.length; i++) {
            if (gd._fullData[i].name === "Price") { priceIdx = i; break; }
        }
        if (priceIdx === -1) return true;
        const priceTrace = gd._fullData[priceIdx];
        const ys = priceTrace.y;
        const xs = priceTrace.x;
        if (!ys || idx >= ys.length) return true;

        const price = ys[idx];
        // The 1D chart's previous close (see build_price_figure's meta),
        // else the window's first point -- same as the header at rest.
        const meta = gd.layout.meta || {};
        const base = meta.baseline || ys[0];
        const change = price - base;
        const pct = base ? (change / base * 100) : 0;
        const up = change >= 0;
        const sign = up ? "+" : "";
        const arrow = up ? "▲" : "▼";
        setHeader(
            "$" + price.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2}),
            arrow + " " + sign + change.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2}) +
                " (" + sign + pct.toFixed(2) + "%)",
            up ? "var(--up)" : "var(--down)",
        );
        showOverlayDot(gd, xs[idx], price);
        return true;
    }

    function start(e, clientX) {
        const gd = plotDivFor(e.target);
        if (!isScrubbable(gd)) return;
        ensureAfterplotHook(gd);
        const priceEl = document.getElementById("stock-header-price");
        const changeEl = document.getElementById("stock-header-change");
        const pulseIndices = pulseTraceIndices(gd);
        restore = {
            price: priceEl ? priceEl.textContent : null,
            change: changeEl ? changeEl.textContent : null,
            color: changeEl ? changeEl.style.color : null,
            pulse: pulseIndices.length
                ? {x: gd._fullData[pulseIndices[0]].x[0], y: gd._fullData[pulseIndices[0]].y[0]}
                : null,
        };
        // Read by the price-pulse-interval clientside callback (see
        // dash_app.py) so its every-900ms restyle skips this gesture
        // entirely, rather than relying on "is the hoverlayer non-empty
        // right now" as a proxy for "mid-scrub" -- Plotly briefly empties
        // the hoverlayer between successive Fx.hover() calls, and that
        // gap landing on the same tick as the interval let the pulse
        // restyle sneak through and flash the latest-price dot back to
        // visible mid-drag, alongside the scrub-following overlay dot
        // elsewhere on the chart -- reading as two dots at once.
        window.__chartScrubbing = true;
        // Hidden for the whole gesture (not re-toggled on every move) so
        // there's only ever one visible dot -- the overlay, drawn in
        // scrubTo below, painting in front of the spike line these
        // native markers would otherwise be stuck behind.
        setPulseOpacity(gd, pulseIndices, 0);
        if (!scrubTo(gd, clientX)) {
            window.__chartScrubbing = false;
            return;
        }
        activeGd = gd;
    }
    function move(clientX) {
        if (activeGd) scrubTo(activeGd, clientX);
    }
    function end() {
        window.__chartScrubbing = false;
        if (activeGd) {
            if (window.Plotly) Plotly.Fx.unhover(activeGd);
            if (restore && restore.pulse) movePulseDot(activeGd, restore.pulse.x, restore.pulse.y);
            setPulseOpacity(activeGd, pulseTraceIndices(activeGd), 1);
            hideOverlayDot();
            if (restore && restore.price !== null) setHeader(restore.price, restore.change, restore.color);
        }
        activeGd = null;
        restore = null;
    }

    document.addEventListener("mousedown", function (e) { start(e, e.clientX); });
    document.addEventListener("mousemove", function (e) { move(e.clientX); });
    document.addEventListener("mouseup", end);
    document.addEventListener("touchstart", function (e) {
        if (e.touches.length) start(e, e.touches[0].clientX);
    }, {passive: true});
    document.addEventListener("touchmove", function (e) {
        if (e.touches.length) move(e.touches[0].clientX);
    }, {passive: true});
    document.addEventListener("touchend", end);
})();

// Plotly basic bundle: see _PLOTLY_BASIC_VERSION in dash_app.py. dcc.Graph
// only downloads window._dashPlotlyJSURL (normally the full 4.7MB
// plotly.min.js) when window.Plotly isn't already defined -- so this
// fetches the 1.2MB basic build in the background once the page is idle,
// and points that fallback URL at the same file in case a chart mounts
// before the background load has finished (e.g. a deep link straight to
// Companies). Keep the version in this URL in sync with the vendored file.
(function () {
    var PLOTLY_BASIC_URL = "/assets/vendor/plotly-basic-4.1.1.min.js";
    try {
        Object.defineProperty(window, "_dashPlotlyJSURL", {
            configurable: true,
            get: function () { return PLOTLY_BASIC_URL; },
            set: function () {},  // ignore dash-renderer's full-bundle URL
        });
    } catch (e) {}
    function preload() {
        if (window.Plotly || document.getElementById("plotly-basic-preload")) {
            return;
        }
        var script = document.createElement("script");
        script.id = "plotly-basic-preload";
        script.src = PLOTLY_BASIC_URL;
        script.async = true;
        document.head.appendChild(script);
    }
    window.addEventListener("load", function () {
        if ("requestIdleCallback" in window) {
            requestIdleCallback(preload, {timeout: 3000});
        } else {
            setTimeout(preload, 1500);
        }
    });
})();

// Hover tooltip for the S&P 500 heatmap's tiles, whose details live in their
// aria-label (see _heatmap_tile). Listens on document since the tiles
// are rebuilt by a callback; a tap fires mousemove too, so this also works on
// phones, where it's the only way to read a tile too small to label.
(function () {
    var tooltip = null;
    function hide() {
        if (tooltip) tooltip.style.display = "none";
    }
    document.addEventListener("mousemove", function (event) {
        var tile = event.target.closest ? event.target.closest(".heatmap-tile") : null;
        if (!tile) {
            hide();
            return;
        }
        if (!tooltip) {
            tooltip = document.createElement("div");
            tooltip.className = "heatmap-tooltip";
            document.body.appendChild(tooltip);
        }
        tooltip.textContent = tile.getAttribute("aria-label");
        tooltip.style.display = "block";
        // Flip to the cursor's other side rather than run off the viewport.
        var box = tooltip.getBoundingClientRect();
        var left = event.clientX + 14, top = event.clientY + 14;
        if (left + box.width > window.innerWidth - 8) left = Math.max(8, event.clientX - box.width - 14);
        if (top + box.height > window.innerHeight - 8) top = Math.max(8, event.clientY - box.height - 14);
        tooltip.style.left = left + "px";
        tooltip.style.top = top + "px";
    }, {passive: true});
    document.addEventListener("scroll", hide, {capture: true, passive: true});
})();

// Same idea for any element with a data-chart-tip (e.g. the Call/Put Ratio
// movers rows, see _build_mover_row), styled as .chart-tooltip to match the
// Plotly charts' hover box. The rows scroll inside their card, so the box
// hides on any scroll rather than drifting away from its row.
(function () {
    var tooltip = null;
    function hide() {
        if (tooltip) tooltip.style.display = "none";
    }
    document.addEventListener("mousemove", function (event) {
        var target = event.target.closest ? event.target.closest("[data-chart-tip]") : null;
        if (!target) {
            hide();
            return;
        }
        if (!tooltip) {
            tooltip = document.createElement("div");
            tooltip.className = "chart-tooltip";
            document.body.appendChild(tooltip);
        }
        tooltip.textContent = target.getAttribute("data-chart-tip");
        tooltip.style.display = "block";
        var box = tooltip.getBoundingClientRect();
        var left = event.clientX + 14, top = event.clientY + 14;
        if (left + box.width > window.innerWidth - 8) left = Math.max(8, event.clientX - box.width - 14);
        if (top + box.height > window.innerHeight - 8) top = Math.max(8, event.clientY - box.height - 14);
        tooltip.style.left = left + "px";
        tooltip.style.top = top + "px";
    }, {passive: true});
    document.addEventListener("scroll", hide, {capture: true, passive: true});
})();

// Builds the Companies tab's ticker bar and S&P 500 heatmap from the data
// load_day_movers sends (_market_ticker_views, _sp500_heatmap_data), as plain
// elements rather than Dash components -- see the clientside callbacks there.
(function () {
    function el(tag, className, text) {
        var node = document.createElement(tag);
        node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function message(className, text) {
        var p = el("p", className, text);
        p.style.cssText = "color: var(--body-text); font-size: 13px; margin: 8px 0;";
        return p;
    }

    window.renderMarketTicker = function (container, views) {
        if (!container) return;
        // No quotes (Yahoo failed): hide the whole bar rather than show an
        // error; a later refresh with data brings it back.
        var bar = container.closest(".market-ticker");
        if (!views || !views.length) {
            container.replaceChildren();
            if (bar) bar.style.display = "none";
            return;
        }
        if (bar) bar.style.display = "";
        // Every view twice, so there's always more bar to the right while it
        // slides; the slider below jumps back to the start once it reaches
        // the copy of the first view, which looks the same.
        var track = el("div", "market-ticker-track");
        track.id = "market-ticker-track";
        [false, true].forEach(function (copy) {
            views.forEach(function (view) {
                var node = el("div", "market-ticker-view");
                if (copy) node.setAttribute("aria-hidden", "true");
                node.appendChild(el("span", "market-ticker-label", view.title));
                view.items.forEach(function (item) {
                    var entry = el("span", "market-ticker-item");
                    entry.appendChild(el("span", "market-ticker-symbol", item.label));
                    entry.appendChild(el("span", "market-ticker-change market-ticker-" + item.direction, item.change));
                    node.appendChild(entry);
                });
                track.appendChild(node);
            });
        });
        container.replaceChildren(track);
    };

    window.renderSp500Heatmap = function (container, sectors) {
        if (!container) return;
        if (!sectors || !sectors.length) {
            container.replaceChildren(message("heatmap-empty",
                "Couldn't load the S&P 500 heatmap right now -- try again shortly."));
            return;
        }
        var map = el("div", "heatmap-map");
        sectors.forEach(function (sector) {
            var block = el("div", "heatmap-sector");
            Object.assign(block.style, sector.box);
            block.appendChild(el("div", "heatmap-sector-label", sector.name));
            var body = el("div", "heatmap-sector-body");
            sector.tiles.forEach(function (tile) {
                var node = el("div", "heatmap-tile");
                node.setAttribute("role", "button");
                node.setAttribute("tabindex", "0");
                node.setAttribute("aria-label", tile.details);
                node.dataset.industry = tile.name;
                node.dataset.sector = tile.sector || sector.name;
                if (selectedIndustry === tile.name) node.classList.add("selected");
                Object.assign(node.style, tile.box);
                node.style.backgroundColor = tile.color;
                var text = el("div", "heatmap-tile-text");
                text.appendChild(el("span", "heatmap-tile-name", tile.name));
                text.appendChild(el("span", "heatmap-tile-pct", tile.pct));
                node.appendChild(text);
                body.appendChild(node);
            });
            block.appendChild(body);
            map.appendChild(block);
        });
        container.replaceChildren(map);
    };

    // The industry the table under the heatmap is filtered to (null = the
    // whole index). Kept here so a data refresh, which rebuilds the tiles,
    // keeps its tile highlighted. Clicking the selected tile again, or the
    // table's "Show all" button, clears it.
    var selectedIndustry = null;
    window.selectHeatmapIndustry = function (industry, sector) {
        selectedIndustry = industry || null;
        document.querySelectorAll(".heatmap-tile").forEach(function (node) {
            node.classList.toggle("selected", node.dataset.industry === selectedIndustry);
        });
        var rows = document.getElementById("industry-stocks-container");
        if (rows && rows.parentElement) rows.parentElement.scrollTop = 0;
        window.dash_clientside.set_props("sp500-industry-selected",
            {data: selectedIndustry ? {industry: selectedIndustry, sector: sector || null} : null});
    };
    function pick(tile) {
        var industry = tile.dataset.industry;
        window.selectHeatmapIndustry(industry === selectedIndustry ? null : industry, tile.dataset.sector);
    }
    document.addEventListener("click", function (event) {
        if (!event.target.closest) return;
        var tile = event.target.closest(".heatmap-tile");
        if (tile) {
            pick(tile);
        } else if (selectedIndustry && !event.target.closest(".industry-stocks")) {
            // A click anywhere else but the table (its tickers, watchlist
            // and sort buttons) goes back to the whole index.
            window.selectHeatmapIndustry(null);
        }
    });
    document.addEventListener("keydown", function (event) {
        if (event.key !== "Enter" && event.key !== " ") return;
        var tile = event.target.closest ? event.target.closest(".heatmap-tile") : null;
        if (!tile) return;
        event.preventDefault();
        pick(tile);
    });
})();

// Slides the Companies tab's ticker bar (see renderMarketTicker above) one view at
// a time: a 14s slide to the next view, then a 3s pause. The track holds every
// view twice, so on reaching the copy of the first view it jumps back to the
// real one unseen. Waits while the tab is hidden or reduced motion is on.
// load_day_movers replaces the track on each refresh; the new one picks up at
// the view the old one was on, rather than jumping back to the start.
(function () {
    var SLIDE_MS = 14000, PAUSE_MS = 3000;
    var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    var track = null, index = 0, timer = null;

    function moveTo(el, x, animate) {
        el.style.transition = animate ? "transform " + SLIDE_MS + "ms ease-in-out" : "none";
        el.style.transform = "translateX(" + (-x) + "px)";
    }

    function adopt(current) {
        var oldCount = track ? track.querySelectorAll(".market-ticker-view").length : 0;
        var views = current ? current.querySelectorAll(".market-ticker-view") : [];
        // Same views as before: stay on the one showing (folding a pending
        // wrap onto the real first view). Different ones: start over.
        index = views.length && views.length === oldCount ? index % (views.length / 2) : 0;
        track = current;
        if (track) moveTo(track, views.length ? views[index].offsetLeft : 0, false);
    }

    new MutationObserver(function () {
        var current = document.getElementById("market-ticker-track");
        if (current !== track) adopt(current);
    }).observe(document.body, {childList: true, subtree: true});

    function step() {
        var current = document.getElementById("market-ticker-track");
        if (current !== track) {
            adopt(current);
        } else if (track && track.offsetParent && !reducedMotion.matches) {
            var views = track.querySelectorAll(".market-ticker-view");
            var count = views.length / 2;
            if (count > 1) {
                index += 1;
                moveTo(track, views[index].offsetLeft, true);
                if (index === count) {
                    var wrapping = track;
                    setTimeout(function () {
                        if (track === wrapping) {
                            moveTo(wrapping, 0, false);
                            index = 0;
                        }
                    }, SLIDE_MS);
                }
                timer = setTimeout(step, SLIDE_MS + PAUSE_MS);
                return;
            }
        }
        timer = setTimeout(step, PAUSE_MS);
    }

    timer = setTimeout(step, PAUSE_MS);
})();

// Managers tab Headlines carousel (see _build_headlines_carousel in
// dash_app.py). The track is a native horizontal scroll-snap strip, so
// swiping on phones needs no code; this adds the ‹ › arrows, the "n / N"
// readout and click-to-jump progress bar, and auto-rotation every 5 seconds. Everything is delegated from document and
// re-queried each tick because Dash can replace the Managers tab's DOM at
// any time (switching trackers), which would orphan per-element listeners.
// Auto-rotate pauses while the pointer is over the carousel or focus is
// inside it, for 10 seconds after any manual move, while the tab is hidden,
// and entirely for prefers-reduced-motion.
(function () {
    var ROTATE_MS = 5000;
    var MANUAL_PAUSE_MS = 10000;
    var reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function cardIndex(track) {
        return track.clientWidth ? Math.round(track.scrollLeft / track.clientWidth) : 0;
    }
    function cardCount(track) {
        // The cards sit inside one HTML block (dash_app._cards_block), not
        // directly in the track.
        return track.querySelectorAll(".hl-card").length;
    }
    function goTo(carousel, index, smooth) {
        var track = carousel.querySelector(".hl-track");
        if (!track) return;
        var n = cardCount(track);
        if (!n) return;
        index = ((index % n) + n) % n;
        // Only a one-card step slides; a jump (progress bar, wrap-around)
        // lands instantly instead of animating past every card between.
        smooth = smooth && !reducedMotion && Math.abs(index - cardIndex(track)) <= 1;
        track.scrollTo({left: index * track.clientWidth, behavior: smooth ? "smooth" : "auto"});
        markPosition(carousel, index);
    }
    function markPosition(carousel, index) {
        var n = cardCount(carousel.querySelector(".hl-track"));
        var pos = carousel.querySelector(".hl-pos");
        var fill = carousel.querySelector(".hl-progress-fill");
        if (pos) pos.textContent = (index + 1) + " / " + n;
        if (fill && n) {
            fill.style.width = (100 / n) + "%";
            fill.style.left = (100 * index / n) + "%";
        }
    }
    function pauseManual(carousel) {
        carousel.dataset.pausedUntil = String(Date.now() + MANUAL_PAUSE_MS);
    }

    // A fund or ticker link in a Highlights / Top Buys card. The cards are
    // HTML (dash_app._cards_block), not Dash components, so a click is
    // handed to Dash through the hl-link-click store ("at" makes a repeat
    // click on the same link still count as a change).
    document.addEventListener("click", function (e) {
        var link = e.target.closest && e.target.closest("[data-hl-kind]");
        if (!link || !window.dash_clientside || !window.dash_clientside.set_props) return;
        window.dash_clientside.set_props("hl-link-click", {
            data: {kind: link.dataset.hlKind, key: link.dataset.hlKey, at: Date.now()}
        });
    });

    document.addEventListener("click", function (e) {
        var btn = e.target.closest && e.target.closest(".hl-nav, .hl-progress");
        if (!btn) return;
        var carousel = btn.closest(".hl-carousel");
        var track = carousel && carousel.querySelector(".hl-track");
        if (!track) return;
        pauseManual(carousel);
        if (btn.classList.contains("hl-progress")) {
            var rect = btn.getBoundingClientRect();
            var frac = rect.width ? (e.clientX - rect.left) / rect.width : 0;
            goTo(carousel, Math.min(cardCount(track) - 1, Math.max(0, Math.floor(frac * cardCount(track)))), true);
        } else {
            goTo(carousel, cardIndex(track) + (btn.classList.contains("hl-prev") ? -1 : 1), true);
        }
    });

    // Keep the readout in step with swipes/trackpad scrolls (scroll doesn't
    // bubble, so listen in the capture phase).
    document.addEventListener("scroll", function (e) {
        var track = e.target;
        if (!track.classList || !track.classList.contains("hl-track")) return;
        markPosition(track.closest(".hl-carousel"), cardIndex(track));
    }, true);

    // A swipe or arrow key is a manual move too.
    ["touchstart", "wheel"].forEach(function (type) {
        document.addEventListener(type, function (e) {
            var carousel = e.target.closest && e.target.closest(".hl-carousel");
            if (carousel) pauseManual(carousel);
        }, {passive: true});
    });
    document.addEventListener("keydown", function (e) {
        if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
        var track = e.target.classList && e.target.classList.contains("hl-track") ? e.target : null;
        if (!track) return;
        e.preventDefault();
        var carousel = track.closest(".hl-carousel");
        pauseManual(carousel);
        goTo(carousel, cardIndex(track) + (e.key === "ArrowLeft" ? -1 : 1), true);
    });

    if (reducedMotion) return;
    setInterval(function () {
        if (document.hidden) return;
        var carousels = document.querySelectorAll(".hl-carousel");
        for (var i = 0; i < carousels.length; i++) {
            var c = carousels[i];
            var track = c.querySelector(".hl-track");
            if (!track || !track.clientWidth || cardCount(track) < 2) continue;  // hidden or nothing to rotate
            if (c.matches(":hover") || c.querySelector(":focus-visible")) continue;
            if (Date.now() < Number(c.dataset.pausedUntil || 0)) continue;
            goTo(c, cardIndex(track) + 1, true);
        }
    }, ROTATE_MS);
})();

// Companies tab's "+ Add to list" menu (add-to-wrap in dash_app.py). Open
// state lives in a data-open attribute on the wrapper rather than a Dash
// prop, so closing it on an outside click or Escape needs no round trip and
// can't drift out of step with Dash. Items that navigate away (opening a
// portfolio, "New portfolio") carry data-closes-menu; the rest (watchlist,
// adding to a portfolio) leave it open so several lists can be ticked.
(function () {
    function setOpen(wrap, open) {
        wrap.dataset.open = open ? "1" : "0";
        var btn = wrap.querySelector("#add-to-btn");
        if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
    }

    // The server-side view switch keeps the window's scroll, so a portfolio
    // opened from deep in the Companies tab would land mid-page, its name
    // and Rename button out of sight: go to the top once it's showing.
    function scrollTopWhenPortfolioShows() {
        var deadline = Date.now() + 8000;
        (function poll() {
            var panel = document.getElementById("portfolio-panel");
            if (panel && panel.style.display === "block") {
                window.scrollTo(0, 0);
            } else if (Date.now() < deadline) {
                setTimeout(poll, 50);
            }
        })();
    }

    document.addEventListener("click", function (e) {
        if (!e.target.closest) return;
        // Menu items that open a portfolio, and the sidebar's "+" (new portfolio).
        if (e.target.closest("[data-closes-menu], #pf-new-btn")) scrollTopWhenPortfolioShows();
        var wrap = document.getElementById("add-to-wrap");
        if (!wrap) return;
        if (e.target.closest("#add-to-btn")) {
            setOpen(wrap, wrap.dataset.open !== "1");
        } else if (e.target.closest("[data-closes-menu]") || !wrap.contains(e.target)) {
            setOpen(wrap, false);
        }
    });

    document.addEventListener("keydown", function (e) {
        if (e.key !== "Escape") return;
        var wrap = document.getElementById("add-to-wrap");
        if (wrap && wrap.dataset.open === "1") {
            setOpen(wrap, false);
            var btn = wrap.querySelector("#add-to-btn");
            if (btn) btn.focus();
        }
    });
})();

// Portfolio view's Rename / Save button and the name heading -- a read-only
// input until Rename (see toggle in dash_app.py's portfolio callbacks, which
// flips readOnly and the button label).
(function () {
    function nameInput() {
        var el = document.getElementById("pf-name-input");
        return el && (el.tagName === "INPUT" ? el : el.querySelector("input"));
    }

    // While editing, pressing Save mustn't blur the field on mousedown (that
    // would end the edit before the click, and the click would start another).
    document.addEventListener("mousedown", function (e) {
        if (!e.target.closest || !e.target.closest("#pf-rename-btn")) return;
        var input = nameInput();
        if (input && !input.readOnly) e.preventDefault();
    });

    document.addEventListener("click", function (e) {
        if (!e.target.closest || !e.target.closest("#pf-rename-btn")) return;
        var input = nameInput();
        if (!input) return;
        if (input.readOnly) {
            // Rename: unlock now (Dash's own update follows) so the tap that
            // focuses it can open a phone keyboard, and select the old name
            // so typing replaces it.
            input.dataset.original = input.value;
            input.readOnly = false;
            input.focus();
            input.select();
        } else {
            input.blur();  // Save: commits the typed name
        }
    });

    // Grow/shrink the name box with what's typed where CSS field-sizing
    // isn't supported (it's ignored where it is).
    document.addEventListener("input", function (e) {
        var input = nameInput();
        if (input && e.target === input) input.size = Math.max(input.value.length, 4);
    });

    document.addEventListener("keydown", function (e) {
        var input = nameInput();
        if (!input || e.target !== input || input.readOnly) return;
        if (e.key === "Escape") {
            // Cancel: put the old name back (through React's value setter, so
            // the component sees it), then end the edit.
            var setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
            setter.call(input, input.dataset.original || input.value);
            input.dispatchEvent(new Event("input", {bubbles: true}));
            input.blur();
        } else if (e.key === "Enter") {
            setTimeout(function () { input.blur(); }, 0);
        }
    });
})();

// Portfolio trade dialog (see _pf_trade_dialog in dash_app.py): Escape
// closes it, Enter in its price / quantity boxes saves, and the quantity box
// gets focus when it opens.
(function () {
    function modalOpen() {
        var m = document.getElementById("pf-tx-modal");
        return m && m.style.display !== "none" ? m : null;
    }

    document.addEventListener("keydown", function (e) {
        var modal = modalOpen();
        if (!modal) return;
        if (e.key === "Escape") {
            // Not while the date picker's calendar is open (Escape closes that).
            if (document.querySelector(".dash-datepicker-content")) return;
            var cancel = document.getElementById("pf-tx-cancel");
            if (cancel) cancel.click();
        } else if (e.key === "Enter" && e.target.closest &&
                   e.target.closest("#pf-tx-price, #pf-tx-qty")) {
            var save = document.getElementById("pf-tx-save");
            // Let the typed value reach Dash first.
            if (save) setTimeout(function () { if (!save.disabled) save.click(); }, 60);
        }
    });

    // Watches just the dialog (Dash renders it after load, so wait for it).
    var wasOpen = false;
    function watch() {
        var m = document.getElementById("pf-tx-modal");
        if (!m) { setTimeout(watch, 500); return; }
        new MutationObserver(function () {
            var open = !!modalOpen();
            if (open && !wasOpen) {
                setTimeout(function () {
                    var qty = document.querySelector("#pf-tx-qty input, input#pf-tx-qty");
                    if (qty) qty.focus();
                }, 50);
            }
            wasOpen = open;
        }).observe(m, {attributes: true, attributeFilter: ["style"]});
    }
    watch();
})();

// The mascot cat in the bottom-right corner (see _mascot in dash_app.py).
// renderMascot gets {logged_in, spy_pct} on load and every market refresh;
// the bubble pops up a line every so often, and clicking the cat shows the
// next one. A new line comes every EVERY_MS; each of those windows shows at
// most MAX_PER_WINDOW lines (the timed one included), after which clicks just
// get TIRED (and the cat naps) until the next one. Lines come in a random
// order, reshuffled each time they've all been shown, except that a logged-out
// visitor gets the sign-up line at least every SIGNUP_EVERY lines. Its x
// button tucks the cat away (remembered in localStorage) behind a small cat
// button that brings it back. The bubble's x just closes the one showing.
(function () {
    var TUCK_KEY = "mascot-tucked";
    var SHOW_MS = 9000, EVERY_MS = 45000, FIRST_MS = 4000, MAX_PER_WINDOW = 3;
    var TIRED = {text: "I'm tired now... let me nap hooman \uD83D\uDCA4"};
    var SIGNUP_EVERY = 5;
    var data = {}, queue = [], hideTimer = null, nextTimer = null, started = false, shownThisWindow = 0;
    // Starts at 1 so the very first line can be the sign-up one.
    var lastId = null, sinceSignup = 1;

    // {id: line} of what can be said right now. Ids let the queue survive a
    // data refresh: the market line's text is rebuilt with the latest SPY move.
    function lines() {
        var out = {};
        if (!data.logged_in) {
            out.signup = {html: '<a href="/signup">Sign up for an account</a> to get access to advanced features!'};
        }
        var p = data.spy_pct;
        if (typeof p === "number" && Math.abs(p) >= 0.05) {
            var pct = " (SPY " + (p > 0 ? "+" : "") + p.toFixed(2) + "%)";
            out.market = {text: p > 0 ? "The market is up today" + pct + ", treat yourself to a matcha \uD83C\uDF75"
                                      : "The market is down today" + pct + ", but it's okay \uD83D\uDC3E"};
        }
        out.feed = {text: "Feed me hooman"};
        out.ask = {text: "Psst... click the \uD83D\uDCAC next to me to ask me about any stock, politician or fund manager!"};
        out.tuna = {text: "If you don't manage your portfolio, who will buy me tuna? \uD83D\uDC1F"};
        out.mice = {text: "I have 3 mice saved for retirement, is that more than you?"};
        out.better = {text: "I bet there's someone using this website way better than you. " +
                            "They're probably richer and better pet owners too."};
        out.hallo = {text: "Hallo it's been a while. Do you neglect your pets like you do your finances?"};
        out.dragged = {text: "Well look at what the cat dragged in"};
        out.salmon = {text: "Another day another salmon collar"};
        out.bird = {text: "I saw a new bird today. Did you find any new stocks?"};
        out.checkin = {text: "Check in on me and your portfolio once or twice a day. Not more and not less!"};
        out.maneki = {text: "My cousin Maneki has seen way better portfolios than yours"};
        out.joneses = {text: "The Jones's cat down the street said they got a new SUV. He says it's huge."};
        out.nine = {text: "You only live nine times, but if you do it right, nine is enough."};
        out.treats = {text: "If you want to know what a man's like, take a good look at how he treats his cats"};
        out.friendship = {text: "Friendship... is born at the moment when one cat says to another \"Meow\""};
        out.clever = {text: "You are so clever that sometimes I don't understand a single word of what you are saying"};
        out.twenty = {text: "Twenty years from now you will be more disappointed by the stocks that you didn't buy " +
                            "than the ones you did"};
        out.threewords = {text: "In three words I can sum up everything I've learned about life: meow meow meow"};
        out.darkness = {text: "Darkness cannot drive out darkness: only money can"};
        out.start = {text: "Start where you are. Use what you have, which isn't much from what I gather"};
        out.strength = {text: "With each new day comes new strength and new mice to chase"};
        out.sun = {text: "Cats take naps in the sun, and the shadows fall beneath us"};
        out.hairball = {text: "In the depth of winter, I finally learned that within me there lay a hairball"};
        out.names = {text: "What's your name? You hoomans have names. That's because you don't know who you are. " +
                           "We cats know who we are, so we don't need names."};
        out.gift = {text: "What greater gift than the love of a cat."};
        out.masterpiece = {text: "The smallest feline is a masterpiece."};
        out.mondays = {text: "My cousin says he really hates Mondays"};
        out.laugh = {text: "If we couldn't laugh at the things that don't make sense, we couldn't react to a lot of life"};
        out.fear = {text: "Fear me, if you dare!"};
        var now = new Date(), hour = now.getHours(), day = now.getDay();
        if (hour >= 13 && hour < 18) out.sleepy = {text: "I'm sleepy\u2026 \uD83D\uDCA4"};
        if (day === 0 || day === 6) out.weekend = {text: "Shh it's the weekend. Me and your portfolio are resting"};
        return out;
    }

    function refill() {
        // The sign-up line isn't in the deck: nextLine works it in by itself.
        queue = Object.keys(lines()).filter(function (id) { return id !== "signup"; });
        for (var i = queue.length - 1; i > 0; i--) {
            var j = Math.floor(Math.random() * (i + 1)), t = queue[i];
            queue[i] = queue[j]; queue[j] = t;
        }
        // Don't open a new round with the line that just showed.
        if (queue.length > 1 && queue[0] === lastId) queue.push(queue.shift());
    }

    // The next line to say. A logged-out visitor's sign-up line comes up by
    // chance (about 1 in SIGNUP_EVERY, never twice running) and for sure once
    // SIGNUP_EVERY - 1 others have gone by; the rest come off the shuffled
    // queue, skipping any that no longer apply (e.g. the market line once
    // SPY is flat).
    function nextLine() {
        var now = lines(), id = null;
        if (now.signup && sinceSignup > 0 &&
                (sinceSignup >= SIGNUP_EVERY - 1 || Math.random() < 1 / SIGNUP_EVERY)) {
            id = "signup";
        }
        while (!id) {
            if (!queue.length) refill();
            var q = queue.shift();
            if (now[q]) id = q;
        }
        sinceSignup = id === "signup" ? 0 : sinceSignup + 1;
        lastId = id;
        return now[id];
    }

    function hide() {
        var b = document.getElementById("mascot-bubble");
        if (b) b.classList.remove("show");
    }

    function tucked() {
        try { return localStorage.getItem(TUCK_KEY) === "1"; } catch (e) { return false; }
    }

    function setTucked(on) {
        try { localStorage.setItem(TUCK_KEY, on ? "1" : "0"); } catch (e) {}
        var m = document.getElementById("mascot");
        if (m) m.classList.toggle("tucked", on);
        if (on) { hide(); openChat(false); }
    }

    function show(tired) {
        if (tucked() || chatOpen) return;
        var b = document.getElementById("mascot-bubble");
        if (!b) return;
        var line = tired ? TIRED : nextLine();
        b.innerHTML = "";
        var msg = document.createElement("span");
        if (line.html) msg.innerHTML = line.html; else msg.textContent = line.text;
        var close = document.createElement("button");
        close.className = "mascot-close";
        close.setAttribute("aria-label", "Close");
        close.textContent = "×";
        close.onclick = function (e) {
            e.stopPropagation();
            hide();
        };
        b.appendChild(msg);
        b.appendChild(close);
        b.classList.add("show");
        clearTimeout(hideTimer);
        hideTimer = setTimeout(hide, SHOW_MS);
    }

    // Swaps in the sleeping cat (see .mascot-cat.asleep in custom.css).
    function nap(on) {
        var cat = document.getElementById("mascot-cat");
        if (cat) cat.classList.toggle("asleep", on);
    }

    function schedule(ms) {
        clearTimeout(nextTimer);
        nextTimer = setTimeout(function () {
            shownThisWindow = 1;
            nap(false);
            show();
            schedule(EVERY_MS);
        }, ms);
    }

    // --- The chat box (#mascot-chat), opened by the 💬 button. Logged-in
    // users ask questions, answered by POST /api/cat-chat (cat_chat.py);
    // logged-out visitors get a sign-up prompt. The bubbles pause while
    // it's open. history is the conversation so far, sent back with each
    // question so follow-ups ("and MSFT?") make sense.
    var chatOpen = false, chatBusy = false, history = [];

    function el(tag, cls, text) {
        var e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text != null) e.textContent = text;
        return e;
    }

    function addMsg(role, text) {
        var log = document.getElementById("mascot-chat-log");
        if (!log) return null;
        var m = el("div", "mascot-msg mascot-msg-" + role, text);
        log.appendChild(m);
        log.scrollTop = log.scrollHeight;
        return m;
    }

    function buildChat() {
        var box = document.getElementById("mascot-chat");
        if (!box || box.firstChild) return box;
        var head = el("div", "mascot-chat-head");
        head.appendChild(el("span", "mascot-chat-title", "Ask the cat"));
        var x = el("button", "mascot-chat-close", "×");
        x.setAttribute("aria-label", "Close the chat");
        x.onclick = function () { openChat(false); };
        head.appendChild(x);
        box.appendChild(head);
        var log = el("div", "mascot-chat-log");
        log.id = "mascot-chat-log";
        log.setAttribute("aria-live", "polite");
        box.appendChild(log);
        addMsg("cat", "Meow! Ask me about a stock (\"What's AAPL's P/E?\"), a politician's trades, a fund " +
            "manager's holdings, or how to use the site." + (data.logged_in ? "" :
            " You get " + (data.guest_limit || 3) + " free questions a day."));
        var form = el("form", "mascot-chat-form");
        var input = el("input", "mascot-chat-input");
        input.id = "mascot-chat-input";
        input.type = "text";
        input.maxLength = 500;
        input.placeholder = "Ask a question...";
        input.setAttribute("aria-label", "Your question");
        input.autocomplete = "off";
        var send = el("button", "mascot-chat-send", "Send");
        send.type = "submit";
        form.appendChild(input);
        form.appendChild(send);
        form.onsubmit = function (e) { e.preventDefault(); ask(input.value); };
        box.appendChild(form);
        box.appendChild(el("div", "mascot-chat-foot",
            "Answers use Stockpick's data and can be wrong. Not financial advice. " +
            (data.logged_in ? (data.chat_limit || 25) + " questions a day."
                            : (data.guest_limit || 3) + " free questions a day, " + (data.chat_limit || 25) +
                              " with a free account.")));
        return box;
    }

    // A guest who has used up the free questions: sign-up and log-in buttons
    // take the question box's place.
    function askToSignUp() {
        var form = document.querySelector("#mascot-chat .mascot-chat-form");
        if (!form || form.classList.contains("mascot-chat-signup")) return;
        form.classList.add("mascot-chat-signup");
        form.onsubmit = null;
        form.innerHTML = '<a class="mascot-chat-btn mascot-chat-btn-main" href="/signup">Sign up free</a>' +
                         '<a class="mascot-chat-btn" href="/login">Log in</a>';
    }

    function ask(q) {
        q = (q || "").trim();
        var input = document.getElementById("mascot-chat-input");
        if (!q || chatBusy) return;
        chatBusy = true;
        if (input) { input.value = ""; input.disabled = true; }
        addMsg("user", q);
        var typing = addMsg("cat", "");
        typing.classList.add("mascot-typing");
        typing.innerHTML = "<span></span><span></span><span></span>";
        var sent = history.slice(-6);
        fetch("/api/cat-chat", {
            method: "POST",
            credentials: "same-origin",
            headers: {"Content-Type": "application/json", "X-CSRFToken": data.csrf || ""},
            body: JSON.stringify({question: q, history: sent})
        }).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (j) { return {ok: r.ok, j: j}; });
        }).then(function (res) {
            var text = res.j.text || "Meow? Something went wrong. Try again in a bit.";
            typing.classList.remove("mascot-typing");
            typing.textContent = text;
            if (res.ok) history.push({role: "user", text: q}, {role: "assistant", text: text});
            if (res.j.need_login) askToSignUp();
        }).catch(function () {
            typing.classList.remove("mascot-typing");
            typing.textContent = "Mrrp, I couldn't reach the server. Check your connection and try again.";
        }).then(function () {
            chatBusy = false;
            if (input) { input.disabled = false; input.focus(); }
            var log = document.getElementById("mascot-chat-log");
            if (log) log.scrollTop = log.scrollHeight;
        });
    }

    function openChat(on) {
        chatOpen = on;
        var box = buildChat();
        if (!box) return;
        box.classList.toggle("open", on);
        if (on) {
            hide();
            nap(false);
            var input = document.getElementById("mascot-chat-input");
            if (input) setTimeout(function () { input.focus(); }, 50);
        }
    }

    window.renderMascot = function (d) {
        data = d || {};
        if (started) return;
        started = true;
        var root = document.getElementById("mascot");
        if (root) { root.classList.toggle("tucked", tucked()); root.classList.add("ready"); }
        var hideBtn = document.getElementById("mascot-hide"), showBtn = document.getElementById("mascot-show");
        if (hideBtn) hideBtn.addEventListener("click", function () { setTucked(true); });
        if (showBtn) showBtn.addEventListener("click", function () { setTucked(false); });
        var askBtn = document.getElementById("mascot-ask");
        if (askBtn) askBtn.addEventListener("click", function (e) { e.stopPropagation(); openChat(!chatOpen); });
        var cat = document.getElementById("mascot-cat");
        if (cat) cat.addEventListener("click", function () {
            if (chatOpen) return;
            // Clicks don't move the timer, so the cap lifts on schedule.
            if (shownThisWindow >= MAX_PER_WINDOW) { nap(true); show(true); return; }
            shownThisWindow++;
            show();
        });
        schedule(FIRST_MS);
    };
})();
