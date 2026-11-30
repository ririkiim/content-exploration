/** Landing page entry point. */

import { initPlaceholder } from "../components/placeholder.js";
import { initMenu } from "../components/menu.js";
import { initTheme } from "../components/theme.js";
import { renderCatalogueStats } from "../components/catalogue-stats.js";
import { initSearch } from "../components/search.js";

function initHome() {
    initTheme();
    initMenu();
    initSearch();

    const searchInput =
        document.querySelector("#search-input");

    initPlaceholder(searchInput);

    renderCatalogueStats({
        total: null,
        monthly: null,
        updatedAt: null
    });
}

document.addEventListener("DOMContentLoaded", initHome);
