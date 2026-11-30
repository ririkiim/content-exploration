/**
 * Controls the header menu and its visibility.
 */

export function initMenu() {
    const toggle = document.querySelector("#menu-toggle");
    const panel = document.querySelector("#menu-panel");

    if (!toggle || !panel) return;

    function setOpen(isOpen) {
        panel.hidden = !isOpen;

        toggle.setAttribute(
            "aria-expanded",
            String(isOpen)
        );
    }

    toggle.addEventListener("click", () => {
        setOpen(panel.hidden);
    });

    document.addEventListener("click", (event) => {
        if (
            !panel.contains(event.target) &&
            !toggle.contains(event.target)
        ) {
            setOpen(false);
        }
    });

    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !panel.hidden) {
            setOpen(false);
            toggle.focus();
        }
    });
}