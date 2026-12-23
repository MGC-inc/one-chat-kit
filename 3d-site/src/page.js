import { machines } from './machines.js';
const beat = (n, body) => `<div class="beat" data-beat="${n}" data-web3d-text>${body}</div>`;
export const links = () => machines.map(m => `<a href="#${m.id}">${m.trade}</a>`).join('');
export const sections = () => machines.map((m, i) => `
<section class="machine${i % 2 ? ' flip' : ''}" id="${m.id}" data-web3d-story aria-label="${m.trade}　${m.name.replaceAll("|", "")}">
  <div class="panel">
    <div class="text">
      ${beat(0, `<p class="trade">${m.trade}</p><h2>${m.name.replaceAll("|", "<wbr>")}</h2><p>${m.about}</p>`)}
      ${beat(1, `<h3>ばらすと、こうなっています</h3><ol class="parts">${m.parts.map(p => `<li><b>${p[1]}</b><span>${p[2]}</span></li>`).join('')}</ol>`)}
      ${beat(2, `<h3>頼んだ言葉</h3><blockquote>${m.said}</blockquote>`)}
      ${beat(3, `<h3>${m.trade}なら</h3><p>${m.use}</p><p class="note">${m.note}</p>`)}
    </div>
    <div class="dots" aria-hidden="true">${m.parts.map((_, k) => `<i>${k + 1}</i>`).join('')}</div>
    <div class="hands">
      ${m.id === 'gears' ? '<div class="modes" role="group" aria-label="どこを回して、どこを止めるか"></div>' : ''}
      <label>手で動かす<input type="range" min="0" max="1000" value="0" aria-label="${m.name.replaceAll("|", "")}を手で動かす"></label>
      <button type="button" aria-pressed="false">ばらす</button>
    </div>
  </div>
</section>`).join('');
