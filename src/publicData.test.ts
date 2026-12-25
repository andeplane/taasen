import { describe, expect, it } from 'vitest';
import rawGeojson from '../houses.geojson?raw';
import { houses } from './data';
import { publicGeojson } from './publicData';
import { makeHouse } from './test/factory';

describe('publicGeojson', () => {
  const raw = JSON.stringify({
    type: 'FeatureCollection',
    owner: 'Kari Nordmann',
    features: [{
      type: 'Feature',
      geometry: { type: 'Point', coordinates: [10.75, 59.95] },
      properties: { adresse: 'Testveien 1', p5: 0.25, registrert_kjoper: 'Kari Nordmann', kjoper_tvetydig: false, nytt_felt: 1 },
    }],
  });

  it('keeps only the public fields', () => {
    expect(JSON.parse(publicGeojson(raw))).toEqual({
      type: 'FeatureCollection',
      features: [{
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [10.75, 59.95] },
        properties: { adresse: 'Testveien 1', p5: 0.25 },
      }],
    });
  });
});

describe('the data the app loads', () => {
  it('has no buyer fields', () => {
    expect(rawGeojson).not.toMatch(/kj[oø]per/i);
  });
  it('has every field the app expects', () => {
    expect(Object.keys(houses[0]).sort()).toEqual(Object.keys(makeHouse()).sort());
  });
});
