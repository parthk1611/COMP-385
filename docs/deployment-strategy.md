# COMP 385 — Ontario Wildfire Deployment Strategy

For the course demo, the proposed strategy is to run **Ontario Ignition Atlas on a prepared Windows laptop** and share the **standalone fire-spread replay** as an HTML file. The Atlas scores historical ignition risk and runs a what-if spread simulation from a selected grid cell. The replay lets viewers compare saved results from the convolutional neural network (CNN) and the Canadian Fire Behaviour Prediction (FBP) simulator.

| Phase | Task | Deployment practice | Proposed team choice | Team justification |
| --- | --- | --- | --- | --- |
| Deployment | Target environment | Host the models and serve predictions | Run the retained 80-iteration ignition model and the FBP what-if simulator on the demo laptop. Serve saved CNN and FBP results through the standalone replay. | The Atlas can respond to date and cell selections. The replay gives viewers a repeatable comparison of how both methods performed on the same historical fires. |
| Deployment | Target environment | Choose where workloads run | Use local hosting for the course demo. Run model training and large data preparation separately on a capable workstation or an on-demand GPU machine if needed. | The demo can reuse trained models and prepared data, so the team only needs heavier compute when rebuilding those artifacts. |
| Deployment | Target environment | Plan for device or network limits | Cache the fuel, terrain, and weather inputs for the planned demo cases. Keep the standalone replay ready as a fallback. | A first-time simulation for a location may need online data. Preparing the cases reduces delays during the presentation and gives the team a way to show spread results if the simulation is unavailable. |
| Deployment | Target environment | Balance cost and user experience | Use the team’s existing laptop and open both demos in a browser. | This avoids recurring hosting fees for the course demo while giving viewers an interactive risk map and an animated fire-spread replay. |
| Deployment | Launching | Prepare and start the application | Install the specified Python dependencies, place the saved model and matching feature cache in the expected folders, and launch with `Start-IgnitionDemo.cmd`. Open the replay HTML directly. | The launch script gives the team a repeatable setup. The Atlas checks that the model and cache match before serving predictions. |
| Deployment | Launching | Give users access | Present the Atlas through the local browser during the demo and include the standalone replay HTML in the course submission. Label the results as historical examples. | The instructor and classmates can see the full workflow in the presentation and reopen the replay independently with a browser. |
| Deployment | Launching | Provide an API to the pipeline | Use the existing Python HTTP API. `/api/predictions` returns daily ignition scores, `/api/cell` returns details for a selected cell, and `/api/spread` runs the FBP what-if simulation. | The browser can request each result through a defined endpoint while the Python server handles model execution and data access. |
| Deployment | Launching | Coordinate the release | Have the model team check predictions, the data team verify the cache and inputs, and the application team rehearse the launch and API calls. Ask a classmate to try the demo and seek wildfire-domain feedback on how the maps and limitations are explained. | These checks cover model output, launch reliability, and whether a viewer can correctly interpret the results. |

## References

- John, M. M., Holmström Olsson, H., & Bosch, J. (2021). [Architecting AI Deployment: A Systematic Review of State-of-the-Art and State-of-Practice Literature](https://doi.org/10.1007/978-3-030-67292-8_2). *Software Business*, 14–29.
- [Ontario Ignition Atlas setup and prediction API](../ignition_demo/README.md)
- [Fire-spread implementation and replay](../capability_2_fire_spread/README.md)
