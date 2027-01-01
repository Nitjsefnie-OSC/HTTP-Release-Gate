import http from 'k6/http';

// No thresholds here: policy/k6.json has them. Without system tags no URL gets into the saved run.
export const options = { vus: 1, iterations: 20, systemTags: [] };

export default function () {
  http.get('http://127.0.0.1:8001/products.json');
}
