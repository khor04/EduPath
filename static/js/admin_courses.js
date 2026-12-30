(() => {
  const report = document.getElementById("courseExport");
  if (!report) return;

  const search = document.getElementById("courseSearch");
  const status = document.getElementById("courseSearchStatus");
  const exportSearch = document.getElementById("courseExportSearch");
  const courses = Array.from(report.querySelectorAll("tbody tr"), row => ({
    row,
    code: row.querySelector("strong").textContent.toLowerCase(),
    name: row.querySelector(".course-name")?.textContent.toLowerCase() || ""
  }));

  function filterCourses() {
    const term = search.value.trim();
    const query = term.toLowerCase();
    let shown = 0;
    for (const { row, code, name } of courses) {
      row.hidden = !code.includes(query) && !name.includes(query);
      if (!row.hidden) shown++;
    }
    report.hidden = shown === 0;
    status.textContent = shown
      ? `${shown} course${shown === 1 ? "" : "s"} shown`
      : "No matching courses. Try a shorter code or name, or clear the search.";
    exportSearch.textContent = term ? ` · Search: ${term}` : "";
  }

  search.addEventListener("input", filterCourses);
  search.addEventListener("keydown", event => {
    if (event.key === "Enter") event.preventDefault();
  });
  filterCourses();
})();
