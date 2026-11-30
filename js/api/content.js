/** Content search API. */

import { API_BASE_URL } from "../config.js"

export async function searchContents(query) {
    const params = new URLSearchParams({ q: query })

    const response = await fetch(
        API_BASE_URL + "/search?" + params.toString()
    )

    if (!response.ok) {
        throw new Error("Search request failed.")
    }

    return response.json()
}
