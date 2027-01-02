/* Shows server-down.html when the server does not answer or answers with a 5xx error.
   Nothing else is cached or changed. After editing server-down.html, raise the number. */
"use strict";

var CACHE = "wakebit-docs-down-2";
var DOWN_PAGE = "server-down.html";

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches
      .open(CACHE)
      .then(function (cache) {
        return cache.add(new Request(DOWN_PAGE, { cache: "reload" }));
      })
      .then(function () {
        return self.skipWaiting();
      })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches
      .keys()
      .then(function (names) {
        return Promise.all(
          names
            .filter(function (name) {
              return name.indexOf("wakebit-docs-down-") === 0 && name !== CACHE;
            })
            .map(function (name) {
              return caches.delete(name);
            })
        );
      })
      .then(function () {
        return self.clients.claim();
      })
  );
});

function downPage(fallback) {
  return caches.match(DOWN_PAGE).then(function (page) {
    if (!page) return fallback || Response.error();
    return page.text().then(function (html) {
      return new Response(html, {
        status: 503,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" }
      });
    });
  });
}

self.addEventListener("fetch", function (event) {
  if (event.request.mode !== "navigate") return;
  event.respondWith(
    fetch(event.request).then(
      function (response) {
        return response.status >= 500 ? downPage(response) : response;
      },
      function () {
        return downPage(null);
      }
    )
  );
});
