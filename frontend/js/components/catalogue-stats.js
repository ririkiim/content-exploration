/**
 * Renders catalogue statistics from serving data.
 */

export function renderCatalogueStats(stats) {
    const total = document.querySelector("#stats-total");
    const monthly = document.querySelector("#stats-monthly");
    const updated = document.querySelector("#stats-updated");

    const format = (value) =>
        value == null ? "—" : Number(value).toLocaleString("en-US");

    if (total) {
        total.textContent =
            `${format(stats.total)} titles indexed`;
    }

    if (monthly) {
        monthly.textContent =
            `+${format(stats.monthly)} this month`;
    }

    if (updated) {
        updated.textContent =
            `Updated ${stats.updatedAt ?? "—"}`;
    }
}