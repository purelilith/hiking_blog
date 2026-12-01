/* Общая карта: обычная и топографическая (переключатель справа вверху) */
window.TropaMap = {
  /* Сообщение под картой (элемент <id>-note); без текста прячет его */
  note: function (id, text) {
    var el = document.getElementById(id + "-note");
    if (!el) return;
    el.textContent = text || "";
    el.hidden = !text;
  },
  /* false и сообщение, если библиотека карты не загрузилась */
  ready: function (id, text) {
    if (typeof L !== "undefined") return true;
    TropaMap.note(id, text);
    return false;
  },
  create: function (id) {
    var osm = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19, attribution: "&copy; участники OpenStreetMap"
    });
    var topo = L.tileLayer("https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png", {
      maxZoom: 17,
      attribution: "Данные: &copy; OpenStreetMap, SRTM · Стиль: &copy; OpenTopoMap (CC-BY-SA)"
    });
    [osm, topo].forEach(function (layer) {
      var errors = 0, loaded = false;
      layer.on("tileload", function () { loaded = true; TropaMap.note(id, ""); });
      layer.on("tileerror", function () {
        if (!loaded && ++errors === 3) {
          TropaMap.note(id, "Подложка карты не загрузилась: линия и места показаны без неё. " +
            "Попробуйте переключить тип карты справа вверху или обновить страницу.");
        }
      });
    });
    var map = L.map(id, { layers: [osm] }).setView([55.75, 37.62], 5);
    L.control.layers({ "Обычная карта": osm, "Топографическая": topo }).addTo(map);
    return map;
  },
  /* Всплывающее окно места; текст вставляется как текст, не как код */
  placePopup: function (p) {
    var box = document.createElement("div");
    var b = document.createElement("strong");
    b.textContent = p.name;
    box.appendChild(b);
    if (p.note) {
      var n = document.createElement("div");
      n.textContent = p.note;
      box.appendChild(n);
    }
    return box;
  }
};
