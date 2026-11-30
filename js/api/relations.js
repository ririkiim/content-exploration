/** Graph API requests. */

import { API_BASE_URL } from "../config.js";

export async function fetchGraph(id) {
    const response = await fetch(
        `${API_BASE_URL}/graph/${encodeURIComponent(id)}`
    );

    if (!response.ok) {
        throw new Error(`Graph request failed: ${response.status}`);
    }

    return response.json();
}
