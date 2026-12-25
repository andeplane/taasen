import type { HouseProperties } from './types';

/**
 * The fields of houses.geojson that may be published. The file in the repository also holds
 * buyers' names; whatever is not listed here is removed before the data is bundled (see
 * vite.config.ts), so a new field stays private until it is added.
 */
const PUBLIC_FIELDS: Record<keyof HouseProperties, true> = {
  adresse: true, gate: true, husnr: true, postnr: true, boligtype: true, tomt_m2: true, gnrbnr: true,
  tinglyst: true, enheter: true, p5: true, salgsband: true, tinglysingsdato: true, eiertid_aar: true,
  bra_klasse: true, bra_min_m2: true, byggeaar: true, etasjer: true, estimat_min_mnok: true,
  estimat_maks_mnok: true,
};

interface RawGeoJSON {
  features: { geometry: unknown; properties: Record<string, unknown> }[];
}

/** The text of houses.geojson with only the public fields left. */
export function publicGeojson(text: string): string {
  const { features } = JSON.parse(text) as RawGeoJSON;
  return JSON.stringify({
    type: 'FeatureCollection',
    features: features.map(({ geometry, properties }) => ({
      type: 'Feature',
      geometry,
      properties: Object.fromEntries(Object.entries(properties).filter(([key]) => Object.hasOwn(PUBLIC_FIELDS, key))),
    })),
  });
}
