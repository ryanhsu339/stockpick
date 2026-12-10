// Gives each view and entity its own URL, so the back button, refresh and
// shared links work. The app's own state stays the source of truth:
//   - app -> URL: callbacks in dash_app.py (see "URL routing") report the
//     open view and loaded entities through set(), and sync() writes the
//     matching path to the browser history;
//   - URL -> app: on page load and on back/forward, request() turns the path
//     into what dash_app.py's routing callback should show.
// "/managers" and "/politicians" on their own are seo_pages.py's index pages,
// which is why those two views live at "/" and "/congress".
(function () {
    var HOME = {manager: "/", company: "/companies", politician: "/congress", portfolio: "/portfolio"};
    var ENTITY = {manager: "/managers/", company: "/companies/", politician: "/politicians/"};
    var BASE_TITLE = "Stockpick: Congress Stock Trades & Hedge Fund 13F Tracker";
    // How long a page load or back/forward gets to finish loading what its
    // URL names before the URL is corrected to what's actually on screen.
    var SETTLE_MS = 15000;
    // A view switch and the entity picked along with it can arrive as two
    // updates; within this long they share one history entry.
    var MERGE_MS = 6000;

    // Loaded entity per view: {id, isDefault, label}. isDefault marks what a
    // view loads on its own, which the view's bare path stands for.
    var state = {view: "manager", manager: null, company: null, politician: null};

    function currentPath() {
        return window.location.pathname.replace(/\/+$/, "") || "/";
    }

    function parse(path) {
        var view = Object.keys(HOME).find(function (v) { return HOME[v] === path; });
        if (view) return {view: view, id: null};
        view = Object.keys(ENTITY).find(function (v) { return path.indexOf(ENTITY[v]) === 0; });
        if (!view) return {view: "manager", id: null};
        var id = path.slice(ENTITY[view].length);
        try { id = decodeURIComponent(id); } catch (e) {}
        return {view: view, id: (view === "company" ? id.toUpperCase() : id.toLowerCase()) || null};
    }

    function statePath() {
        var entity = state[state.view];
        if (!ENTITY[state.view] || !entity || !entity.id) return HOME[state.view];
        var path = ENTITY[state.view] + encodeURIComponent(entity.id);
        return entity.isDefault && !samePath(path, currentPath()) ? HOME[state.view] : path;
    }

    // Case-insensitive: /companies/nvda is the same page as /companies/NVDA.
    function samePath(a, b) {
        return a.toLowerCase() === b.toLowerCase();
    }

    var settling = null;       // timer, while a requested URL is still loading
    var syncTimer = null;
    var pushedView = "manager";
    var viewPushedAt = 0;

    function settle() {
        clearTimeout(settling);
        settling = null;
    }

    function startSettling() {
        clearTimeout(settling);
        settling = setTimeout(function () {
            settling = null;
            sync(true);
        }, SETTLE_MS);
    }

    function sync(replace) {
        var path = statePath();
        if (samePath(path, currentPath())) {
            settle();
            pushedView = state.view;
        } else if (settling) {
            return;
        } else {
            var viewChanged = state.view !== pushedView;
            var merge = !viewChanged && Date.now() - viewPushedAt < MERGE_MS;
            window.history[replace === true || merge ? "replaceState" : "pushState"](null, "", path);
            viewPushedAt = viewChanged ? Date.now() : 0;
            pushedView = state.view;
        }
        var entity = state[state.view];
        document.title = entity && entity.label && path !== HOME[state.view]
            ? entity.label + " | Stockpick" : BASE_TITLE;
    }

    function request(route, initial) {
        var loaded = state[route.view];
        if (initial) {
            route.load = !!route.id;
        } else if (!ENTITY[route.view]) {
            route.load = false;
        } else if (route.id) {
            route.load = !loaded || !loaded.id || loaded.id.toLowerCase() !== route.id.toLowerCase();
        } else {
            route.load = !!loaded && !loaded.isDefault;
        }
        route.initial = initial;
        route.at = Date.now();
        return route;
    }

    startSettling();

    window.stockpickRoutes = {
        initial: function () { return request(parse(currentPath()), true); },
        currentView: function () { return state.view; },
        set: function (key, value) {
            state[key] = value;
            // Deferred so updates from one callback land as one change.
            clearTimeout(syncTimer);
            syncTimer = setTimeout(sync, 30);
        },
    };

    window.addEventListener("popstate", function () {
        if (!window.dash_clientside || !window.dash_clientside.set_props) return;
        startSettling();
        window.dash_clientside.set_props("route-pop", {data: request(parse(currentPath()), false)});
    });
})();
