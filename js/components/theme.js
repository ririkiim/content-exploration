/**
 * Manages color themes and persists user preferences.
 */

const STORAGE_KEY = "kontext-theme";
const DEFAULT_THEME = "black";

const AVAILABLE_THEMES = [
    "black",
    "pistachio",
    "blue"
];

function isValidTheme(theme) {
    return AVAILABLE_THEMES.includes(theme);
}

function getSavedTheme() {
    try {
        return localStorage.getItem(STORAGE_KEY);
    } catch {
        return null;
    }
}

function saveTheme(theme) {
    try {
        localStorage.setItem(STORAGE_KEY, theme);
    } catch {
        // Continue without persistence if storage is unavailable.
    }
}

export function applyTheme(theme) {
    if (!isValidTheme(theme)) return;

    document.documentElement.dataset.theme = theme;

    document
        .querySelectorAll("[data-theme-option]")
        .forEach((button) => {
            const isSelected =
                button.dataset.themeOption === theme;

            button.setAttribute(
                "aria-pressed",
                String(isSelected)
            );
        });

    saveTheme(theme);
}

export function initTheme() {
    const savedTheme = getSavedTheme();

    applyTheme(
        isValidTheme(savedTheme)
            ? savedTheme
            : DEFAULT_THEME
    );

    document
        .querySelectorAll("[data-theme-option]")
        .forEach((button) => {
            button.addEventListener("click", () => {
                applyTheme(button.dataset.themeOption);
            });
        });
}