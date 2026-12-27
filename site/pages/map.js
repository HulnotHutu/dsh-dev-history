/* 架构：围绕整图组织演进——区域与精选决策来自 content/narrative.json 的「架构区域」章节 */
(function () {
  'use strict';
  window.DSH_ARCH.pages.register('map', {
    render: function (root, api) {
      var S = api.static, C = api.site;
      var CN = S['序数'];
      var bySlug = {};
      api.data.notes.forEach(function (x) { bySlug[x.n] = x; });
      var html =
        '<p class="lede">' + api.esc(api.fill(C['架构-导语'])) + '</p>' +
        '<figure class="map-embed">' +
        '<figcaption>' + api.esc(S['架构-图注']) + ' · <a href="dsh-architecture.html" target="_blank" rel="noopener">' + api.esc(S['架构-打开整图']) + '</a></figcaption>' +
        '<iframe id="arch-frame" title="' + api.esc(S['架构-iframe标题']) + '" loading="lazy"></iframe>' +
        '</figure>';
      html += api.regions.map(function (r, idx) {
        return '<section class="region"><h2><span class="vol">' + CN[idx] + '</span> ' + api.esc(r.name) + '</h2>' +
          '<p class="region-desc">' + api.esc(r.lead || r.desc || '') + '</p>' +
          (r.points && r.points.length
            ? '<ul class="narr-points">' + r.points.map(function (pt) {
              return '<li><span class="pt-label">' + api.esc(pt.label) + '</span><span class="pt-text">' + api.esc(pt.text) + '</span></li>';
            }).join('') + '</ul>'
            : '') +
          '<ul class="keys">' + r.items.map(function (it) {
            var note = bySlug[it.slug];
            var s = note ? note.s : 'i';
            var d = note ? note.d.slice(5) : '';
            var title = ((api.zh[it.slug] && api.zh[it.slug].t) || (note && note.t) || it.slug).replace(/`/g, '');
            return '<li class="' + s + '"><a class="k-item" href="#/ledger?q=' + encodeURIComponent(it.slug) + '">' +
              '<span class="k-head"><span class="mark" aria-hidden="true">' + api.MARK[s] + '</span>' +
              (d ? '<span class="k-date">' + d + '</span>' : '') +
              '<span class="k-title">' + api.esc(title) + '</span></span>' +
              '<span class="k-gloss">' + api.esc(it.gloss) + '</span></a></li>';
          }).join('') + '</ul></section>';
      }).join('');
      root.innerHTML = html;
      root.querySelector('#arch-frame').src = 'dsh-architecture.html';
    }
  });
})();
