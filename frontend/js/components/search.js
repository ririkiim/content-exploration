/** Search interaction and navigation. */

import { searchContents } from "../api/content.js"

export function initSearch() {
    const form = document.querySelector("#search-form")
    const input = document.querySelector("#search-input")
    const results = document.querySelector("#search-results")

    if (!form || !input || !results) return

    form.addEventListener("submit", async (event) => {
        event.preventDefault()

        const query = input.value.trim()

        if (!query) return

        results.hidden = false
        results.textContent = "Searching..."

        try {
            const contents = await searchContents(query)

            results.replaceChildren()

            if (!contents.length) {
                results.textContent = "No results found."
                return
            }

            for (const content of contents) {
                const link = document.createElement("a")

                link.className = "search-result"
                link.href = "./explore.html?id=" +
                    encodeURIComponent(content.id)

                const title = document.createElement("span")
                title.textContent = content.title

                const type = document.createElement("small")
                type.textContent = content.type

                link.append(title, type)
                results.append(link)
            }
        } catch (error) {
            results.textContent = error.message
        }
    })

    document.addEventListener("click", (event) => {
        if (!form.contains(event.target)) {
            results.hidden = true
        }
    })
}
