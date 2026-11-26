"use strict";

const add = document.getElementById("add-option");
const total = document.getElementById("id_options-TOTAL_FORMS");
const rows = document.getElementById("option-rows");
const template = document.getElementById("new-option");

if (add && total && rows && template) {
  add.hidden = false;
  const status = document.getElementById("option-status");
  const update = () => {
    add.disabled = Number(total.value) >= 10;
    status.textContent = add.disabled ? "Добавлено 10 вариантов." : "";
  };
  update();
  add.addEventListener("click", () => {
    const index = Number(total.value);
    if (index >= 10) return;
    const row = template.content.cloneNode(true);
    for (const node of row.querySelectorAll("[name], [id], [for]")) {
      for (const attribute of ["name", "id", "for"]) {
        if (node.hasAttribute(attribute)) {
          node.setAttribute(attribute, node.getAttribute(attribute).replaceAll("__prefix__", String(index)));
        }
      }
    }
    const input = row.querySelector("input[type=text]");
    rows.append(row);
    total.value = String(index + 1);
    update();
    input.focus();
  });
}
