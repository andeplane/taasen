// Fails if a buyer's name, or the name of a buyer field, is anywhere in the built site.
//   node check-names.js [dist]
// Prints counts and files only, never a name: the log of a public build is public.
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import process from 'node:process';

const dist = process.argv[2] ?? 'dist';
const FIELDS = ['registrert_kjoper', 'kjoper_tvetydig'];

const plain = text => text.normalize('NFC').toLowerCase();
const escaped = text => text.replace(/[^\x20-\x7e]/g, c => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`);

const names = new Set();
const add = value => {
  if (!value) return;
  for (const name of [value, ...value.split(',')]) if (name.trim()) names.add(plain(name.trim()));
};
JSON.parse(readFileSync('houses.geojson', 'utf8')).features.forEach(f => add(f.properties.registrert_kjoper));
JSON.parse(readFileSync('houses.json', 'utf8')).nodes.forEach(n => add(n.registrert_kjoper));

const files = readdirSync(dist, { recursive: true, withFileTypes: true })
  .filter(entry => entry.isFile()).map(entry => join(entry.parentPath, entry.name));
const fail = message => {
  process.stderr.write(`${message}\n`);
  process.exitCode = 1;
};
if (!names.size) fail('No known names to look for: houses.geojson and houses.json have changed form');
if (!files.length) fail(`${dist} is empty`);

for (const file of files) {
  const text = plain(readFileSync(file, 'utf8'));
  const fields = FIELDS.filter(field => text.includes(field));
  if (fields.length) fail(`${file}: holds the field ${fields.join(', ')}`);
  const found = [...names].filter(name => text.includes(name) || text.includes(escaped(name)));
  if (found.length) fail(`${file}: holds ${found.length} buyers' names`);
}
if (!process.exitCode) {
  process.stdout.write(`None of ${names.size} known names, and no buyer field, in the ${files.length} files of ${dist}\n`);
}
