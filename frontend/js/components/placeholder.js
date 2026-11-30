/**
 * Rotating search placeholders for the landing page.
 * Pauses while the user interacts with the search field.
 */

const SEARCH_COPY = [
    "Oddly connected.",
    "Nothing in particular.",
    "A little off topic.",
    "In other contexts.",
    "You might end up anywhere.",
    "Not entirely random.",
    "Off on a tangent.",
    "One thing led to another.",
    "A productive distraction.",
    "So much for a quick search."
];

export function initPlaceholder(input) {
    if (!input) return;

    const interval = 4000;
    const fadeDuration = 250;

    let index = Math.floor(Math.random() * SEARCH_COPY.length);
    let timer = null;
    let fadeTimer = null;

    input.placeholder = SEARCH_COPY[index];

    function rotate() {
        if (input.value || document.activeElement === input) {
            return;
        }

        input.classList.add("placeholder-fade");

        fadeTimer = setTimeout(() => {
            index = (index + 1) % SEARCH_COPY.length;

            input.placeholder = SEARCH_COPY[index];
            input.classList.remove("placeholder-fade");

            fadeTimer = null;
        }, fadeDuration);
    }

    function stop() {
        clearInterval(timer);
        clearTimeout(fadeTimer);

        timer = null;
        fadeTimer = null;

        input.classList.remove("placeholder-fade");
    }

    function start() {
        stop();

        if (!input.value && document.activeElement !== input) {
            timer = setInterval(rotate, interval);
        }
    }

    input.addEventListener("focus", stop);
    input.addEventListener("blur", start);

    start();
}