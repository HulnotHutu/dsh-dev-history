/* 「解读」独立页（#/interpret）：最新一篇决策的模型解读稿。
   数据来自 content/narrative.json 的 site['最新解读']（由 tools/interpret.py 生成），UI 标签来自 static.json。 */
(function () {
  'use strict';
  window.DSH_ARCH.pages.register('interpret', {
    render: function (root, api) {
      var S = api.static;
      var it = api.site['最新解读'];
      if (!it) {
        root.innerHTML = '<p class="small muted">' + api.esc(S['解读-空状态'] || '') + '</p>';
        return;
      }
      function rows(list, labelKey, textKey) {
        return '<ul class="narr-points">' + (list || []).map(function (x) {
          return '<li><span class="pt-label">' + api.esc(x[labelKey]) + '</span><span class="pt-text">' + api.esc(x[textKey]) + '</span></li>';
        }).join('') + '</ul>';
      }
      var relLinks = (it.rel_slugs || []).filter(function (slug) {
        return slug !== it.slug && (api.zh[slug] || api.data.notes.some(function (n) { return n.n === slug; }));
      }).map(function (slug) {
        var title = ((api.zh[slug] && api.zh[slug].t) || slug).replace(/`/g, '');
        return '<a href="#/ledger?q=' + encodeURIComponent(slug) + '">' + api.esc(title) + '</a>';
      }).join(' · ');

      root.innerHTML =
        '<section class="interpret">' +
        '<p class="lede interp-lead">' + api.esc(it.title) + '</p>' +
        '<p class="interp-meta small muted">' + api.esc(it.date) + ' · ' + api.esc(S['状态名'][it.status] || '') + '</p>' +
        '<p class="small muted interp-note">' + api.esc(S['解读-说明']) + '</p>' +
        '<div class="interp-pair">' +
        '<div><h3 class="interp-lbl">' + api.esc(S['解读-起因']) + '</h3><p>' + api.esc(it.why) + '</p></div>' +
        '<div><h3 class="interp-lbl">' + api.esc(S['解读-目的']) + '</h3><p>' + api.esc(it.goal) + '</p></div>' +
        '</div>' +
        '<h3 class="interp-sub">' + api.esc(S['解读-思路']) + '</h3><p class="interp-para">' + api.esc(it.idea) + '</p>' +
        '<h3 class="interp-sub">' + api.esc(S['解读-流程']) + '</h3>' +
        '<ol class="interp-steps">' + it.steps.map(function (s) {
          return '<li><b>' + api.esc(s.label) + '</b><span>' + api.esc(s.text) + '</span></li>';
        }).join('') + '</ol>' +
        '<h3 class="interp-sub">' + api.esc(S['解读-原理']) + '</h3>' + rows(it.why_it_works, 'problem', 'reason') +
        '<h3 class="interp-sub">' + api.esc(S['解读-取舍']) + '</h3>' + rows(it.tradeoffs, 'title', 'text') +
        '<h3 class="interp-sub">' + api.esc(S['解读-关联']) + '</h3><p class="interp-para">' + api.esc(it.context_link) + '</p>' +
        (relLinks ? '<p class="small muted interp-rel">' + relLinks + '</p>' : '') +
        '<p class="interp-link"><a href="#/ledger?q=' + encodeURIComponent(it.slug) + '">' + api.esc(S['解读-原文链接']) + '</a></p>' +
        '</section>';
    }
  });
})();
