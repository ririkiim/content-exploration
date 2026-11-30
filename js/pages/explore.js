/** Exploration page entry point. */

import { initTheme } from "../components/theme.js";
import { fetchGraph } from "../api/relations.js";
import { createGraph, appendGraph } from "../graph/renderer.js";
import { renderDetail } from "../components/detail-panel.js";

export async function initExplore() {
    initTheme();

    const params = new URLSearchParams(location.search);
    const rootId = params.get("id");

    const status = document.querySelector("#graph-status");

    if (!rootId) {
        status.textContent = "No content selected.";
        return;
    }

    if (!window.cytoscape) {
        status.textContent = "Graph library could not load.";
        return;
    }

    const cy = createGraph(
        document.querySelector("#graph")
    );

    const expanded = new Set();
    const loading = new Set();

    async function expand(id) {
        if (expanded.has(id) || loading.has(id)) return;

        loading.add(id);

        try {
            status.textContent = "Exploring...";

            const graph = await fetchGraph(id);

            appendGraph(cy, graph);
            expanded.add(id);

            status.textContent =
                `${cy.nodes().length} titles explored`;

        } catch (error) {
            status.textContent = error.message;
            console.error(error);
        } finally {
            loading.delete(id);
        }
    }

    cy.on("tap", "node", async (event) => {
        const node = event.target;

        const concepts = node.connectedEdges()
            .flatMap(edge => edge.data("concepts") || []);

        renderDetail(
            node.data(),
            [...new Set(concepts)]
        );

        await expand(node.id());
    });

    await expand(rootId);

    const root = cy.getElementById(rootId);

    if (root.length) {
        root.select();
        renderDetail(root.data());
    }
}


