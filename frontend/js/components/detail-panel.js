/** Selected content information. */

export function renderDetail(node, concepts = []) {
    document.querySelector("#detail-title").textContent =
        node.title;

    document.querySelector("#detail-type").textContent =
        node.type;

    document.querySelector("#detail-concepts").textContent =
        concepts.length
            ? concepts.join(" · ")
            : "No connection details selected.";
}
