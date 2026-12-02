import config from './implementation.js';
process.env.FOUNDRY_PROVIDER='openai';
export default {...config,model:process.env.OPENAI_MODEL||'gpt-4.1-mini'};
