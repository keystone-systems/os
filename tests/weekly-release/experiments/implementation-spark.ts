import config from './implementation.js';
process.env.FOUNDRY_PROVIDER='spark';
export default {...config,model:process.env.SPARK_MODEL||'GLM-5.3-Flash-EXL3'};
