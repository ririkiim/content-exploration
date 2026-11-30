/** Graph rendering and incremental expansion. */

export function createGraph(container) {
    const css = getComputedStyle(document.documentElement);

    const color = (name) =>
        css.getPropertyValue(name).trim();

    return window.cytoscape({
        container,

        elements: [],

        style: [
            {
                selector: "node",
                style: {
                    "shape": "ellipse",
                    "width": 64,
                    "height": 64,
                    "background-color": "#999999",
                    "border-width": 2,
                    "border-color": color("--border-color"),
                    "label": "data(title)",
                    "font-size": 11,
                    "color": color("--text-primary"),
                    "text-valign": "bottom",
                    "text-margin-y": 8,
                    "text-wrap": "wrap",
                    "text-max-width": 120
                }
            },
            {
                selector: 'node[type = "movie"]',
                style: {
                    "background-color": color("--color-movie")
                }
            },
            {
                selector: 'node[type = "tv"]',
                style: {
                    "background-color": color("--color-series")
                }
            },
            {
                selector: 'node[type = "book"]',
                style: {
                    "background-color": color("--color-book")
                }
            },
            {
                selector: "node:selected",
                style: {
                    "border-width": 4,
                    "border-color": color("--text-primary")
                }
            },
            {
                selector: "edge",
                style: {
                    "width": 1.5,
                    "line-color": color("--text-secondary"),
                    "opacity": 0.5,
                    "curve-style": "bezier"
                }
            }
        ],

        minZoom: 0.2,
        maxZoom: 3
    });
}

export function appendGraph(cy, graph) {
    cy.batch(() => {
        for (const node of graph.nodes) {
            if (!cy.getElementById(node.id).length) {
                cy.add({
                    group: "nodes",
                    data: node
                });
            }
        }

        for (const edge of graph.edges) {
            const id = "edge:" + JSON.stringify(
                [edge.source, edge.target].sort()
            );

            if (!cy.getElementById(id).length) {
                cy.add({
                    group: "edges",
                    data: { ...edge, id }
                });
            }
        }
    });

    cy.layout({
        name: "cose",
        animate: false,
        randomize: true,
        padding: 50,
        nodeRepulsion: 15000,
        idealEdgeLength: 130
    }).run();
}
