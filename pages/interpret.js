/* 「解读」独立页（#/interpret）：只展示当前最新的一篇决策解读。
   数据来自 content/narrative.json 的 site['最新解读']（由 tools/interpret.py 从项目内部 interpretations/ 存档中选出最新一篇写入）。 */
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
      var srcList = (it.sources || []).map(function (s) {
        var isArch = !s.category || s.category === 'architecture';
        var href = isArch ? ('#/ledger?q=' + encodeURIComponent(s.slug))
          : ('https://github.com/deepseek-ai/deepseek-harness/blob/master/' + (s.path || ''));
        return '<li><a href="' + api.esc(href) + '"' + (isArch ? '' : ' target="_blank" rel="noopener"') + '>' + api.esc(s.title) + '</a>' +
          '<span class="src-rel">' + api.esc(s.date) + ' · ' + api.esc(s.category || '') + ' · ' + api.esc(s.relation) + '</span></li>';
      }).join('');
      var stats = it.evidence_stats || {};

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
        '<p class="interp-link"><a href="#/ledger?q=' + encodeURIComponent(it.slug) + '">' + api.esc(S['解读-原文链接']) + '</a></p>' +
        (srcList ? '<details class="interp-sources"><summary>' + api.esc(S['解读-来源标题']) +
          '（' + (it.sources || []).length + '）</summary>' +
          (stats.verified ? '<p class="small muted">' + api.esc(api.fill(S['解读-核验说明'], { verified: stats.verified, extracted: stats.extracted })) + '</p>' : '') +
          '<ul class="src-list">' + srcList + '</ul></details>' : '') +
        '</section>';
    }
  });
})();
